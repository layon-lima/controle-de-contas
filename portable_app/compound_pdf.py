"""PDF único para pagamentos compostos e recuperação segura dos grupos antigos."""
from __future__ import annotations

import hashlib
import re
import shutil
import os
import json
from contextlib import ExitStack
from pathlib import Path
from datetime import datetime

import fitz

if __package__:
    from . import pdf_workflows, receipt_matching, r2_bridge
else:
    import pdf_workflows, receipt_matching, r2_bridge

MARK = "PDF_UNIFICADO_V1"


def merge_compound(originals, receipt, output):
    """Preserve each original, append receipt exactly once."""
    pdf_workflows.check_pdf(receipt)
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    with fitz.open() as result:
        expected = 0
        for path in originals:
            if path is not None:
                with fitz.open(str(path)) as bill:
                    if not bill.page_count or bill.needs_pass:
                        raise ValueError("PDF original inválido.")
                    result.insert_pdf(bill)
                    expected += bill.page_count
        with fitz.open(stream=receipt, filetype="pdf") as proof:
            result.insert_pdf(proof)
            expected += proof.page_count
        result.save(str(output), garbage=4, deflate=True)
    pdf_workflows.check_pdf(output.read_bytes())
    with fitz.open(str(output)) as check:
        if check.page_count != expected:
            raise RuntimeError("Número de páginas divergente.")
    return expected


def page_signature(page):
    # Renderização idêntica e texto idêntico: não confundir recibos distintos.
    pix = page.get_pixmap(matrix=fitz.Matrix(1.5, 1.5), alpha=False)
    h = hashlib.sha256()
    h.update(str((page.rect, pix.width, pix.height)).encode())
    h.update(pix.samples)
    h.update(page.get_text().encode())
    return h.digest()


def recover_legacy(documents, total_cents, paid_on, e2e):
    """Old version appended the identical receipt to every account PDF.
    Select the common suffix only if its payment facts match the group.
    Never deduplicate pages of the actual bills.
    """
    with ExitStack() as stack:
        docs = [stack.enter_context(fitz.open(stream=b, filetype="pdf")) for b in documents]
        sigs = [[page_signature(p) for p in d] for d in docs]
        common = 0
        while common < min(map(len, sigs)) and len({s[-1-common] for s in sigs}) == 1:
            common += 1
        if not common:
            raise ValueError("Comprovante comum não encontrado.")
        # Largest common suffix is the expected receipt; if it contains
        # other shared pages, avoid guessing boundaries: stop on ambiguity.
        candidates = []
        for n in range(1, common + 1):
            with fitz.open() as proof:
                proof.insert_pdf(docs[0], from_page=len(docs[0])-n)
                text = receipt_matching.receipt_text(proof.tobytes())
            facts = receipt_matching._receipt_facts(text)
            value = facts.get("receipt_value")
            if value is None or receipt_matching.money_cents(value) != total_cents:
                continue
            if facts.get("payment_date") and facts["payment_date"] != paid_on:
                continue
            if e2e and e2e not in receipt_matching._labels(text)["e2e"]:
                continue
            if not facts.get("recipient"):
                continue
            candidates.append(n)
        if len(candidates) != 1:
            raise ValueError("Não foi possível delimitar o comprovante com segurança.")
        n = candidates[0]
        with fitz.open() as final:
            expected = n
            for doc in docs:
                count = len(doc)-n
                if count:
                    final.insert_pdf(doc, from_page=0, to_page=count-1)
                    expected += count
            final.insert_pdf(docs[0], from_page=len(docs[0])-n)
            output = final.tobytes(garbage=4, deflate=True)
        pdf_workflows.check_pdf(output)
        with fitz.open(stream=output, filetype="pdf") as check:
            if len(check) != expected:
                raise RuntimeError("Páginas divergentes.")
        return output, expected


def repair_legacy(server):
    """Offline migration; only explicit compound groups, never new payments."""
    server.require_r2_for_pdf_upload()
    with server.connection() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT p.id AS payment_id,p.conta_id,p.valor_pago,p.data_pagamento,"
            "p.pdf_comprovante,p.detalhes_conferencia,c.pdf_conta "
            "FROM pagamentos p JOIN contas c ON c.id=p.conta_id "
            "WHERE p.detalhes_conferencia LIKE 'Pagamento composto confirmado. GRUPO:%' "
            "ORDER BY p.conta_id,p.id")]
    groups = {}
    for row in rows:
        detail = row["detalhes_conferencia"]
        match = re.search(r"GRUPO:([a-f0-9]{24})\b", detail)
        if match:
            groups.setdefault(match.group(1), []).append(row)
    failed = 0
    done = 0
    for group, members in groups.items():
        if all(MARK in r["detalhes_conferencia"] for r in members):
            continue
        try:
            if any(MARK in r["detalhes_conferencia"] for r in members):
                raise ValueError("Grupo parcialmente marcado.")
            repair_group(server, group, members)
            done += 1
        except Exception as exc:
            failed += 1
            print("GRUPO", group, "PRESERVADO:", str(exc), flush=True)
    print("Grupos corrigidos:", done, "| Pendentes:", failed, flush=True)
    return failed


def repair_group(server, group, members):
    ids = [int(r["conta_id"]) for r in members]
    if not 2 <= len(ids) <= 20 or len(set(ids)) != len(ids):
        raise ValueError("Grupo inconsistente.")
    dates = {str(r["data_pagamento"]) for r in members}
    markers = {re.search(r"SHA256:([a-f0-9]{64})(?: E2E:([A-Z0-9]+))?", r["detalhes_conferencia"]).groups()
               for r in members}
    if len(dates) != 1 or len(markers) != 1:
        raise ValueError("Datas ou comprovantes diferentes.")
    _, e2e = next(iter(markers))
    total = sum(receipt_matching.money_cents(r["valor_pago"]) for r in members)
    remote = r2_bridge.enabled()
    records = []
    with server.LOCK, server.connection(write=True) as conn:
        conn.execute("BEGIN IMMEDIATE")
        for row in members:
            aid = int(row["conta_id"])
            if conn.execute("SELECT COUNT(*) FROM pagamentos WHERE conta_id=?", (aid,)).fetchone()[0] != 1:
                raise ValueError("Conta com mais de um registro de pagamento.")
            raw = str(row["pdf_conta"] or "").strip()
            path = Path(raw) if raw else None
            if path is not None and not path.is_file():
                path = None
            local = path.read_bytes() if path else None
            previous = (r2_bridge.read_pdf(aid) if remote and
                        r2_bridge.metadata(aid, fresh=True) is not None else None)
            if local is not None and previous is not None and local != previous:
                raise ValueError("Cópias local e R2 divergem.")
            data = previous if previous is not None else local
            if data is None:
                raise ValueError("PDF indisponível na conta " + str(aid))
            pdf_workflows.check_pdf(data)
            records.append((row, path, local, previous, data))
        paths = [path.resolve() for _, path, _, _, _ in records if path]
        if len(set(paths)) != len(paths):
            raise ValueError("Caminhos locais compartilhados.")
        output, pages = recover_legacy([r[4] for r in records], total, next(iter(dates)), e2e)
        # Persistent copies of all original bytes, not just a DB backup.
        folder = server.APP_DIR / "backups" / ("pdf_composto_" + group + "_" + datetime.now().strftime("%Y%m%d_%H%M%S_%f"))
        folder.mkdir(parents=True, exist_ok=False)
        for row, path, local, previous, data in records:
            aid = int(row["conta_id"])
            (folder / (str(aid) + ".pdf")).write_bytes(data)
        (folder / "manifest.json").write_text(json.dumps(members, ensure_ascii=False, indent=2), encoding="utf-8")
        attempted = []
        try:
            for row, path, local, previous, _ in records:
                aid = int(row["conta_id"])
                attempted.append((aid, path, local, previous))
                if path:
                    temp = path.with_name("." + path.name + "." + group + ".part")
                    try:
                        temp.write_bytes(output)
                        os.replace(temp, path)
                    finally:
                        temp.unlink(missing_ok=True)
                if remote:
                    r2_bridge.write_pdf(aid, output, pages)
                conn.execute("UPDATE pagamentos SET detalhes_conferencia=detalhes_conferencia||? WHERE id=?",
                             (" " + MARK, row["payment_id"]))
            conn.commit()
        except Exception:
            errors = []
            for aid, path, local, previous in reversed(attempted):
                try:
                    if path:
                        temp = path.with_name("." + path.name + "." + group + ".rollback")
                        temp.write_bytes(local)
                        os.replace(temp, path)
                except Exception:
                    errors.append("local " + str(aid))
                if remote:
                    try:
                        if previous is None:
                            r2_bridge.delete_pdf(aid)
                        else:
                            r2_bridge.write_pdf(aid, previous)
                    except Exception:
                        errors.append("R2 " + str(aid))
            if errors:
                raise RuntimeError("Recuperação manual necessária: " + ", ".join(errors) + "; backup: " + str(folder))
            raise
    print("GRUPO", group, "| contas:", ids, "| páginas:", pages, "| backup:", folder, flush=True)


if __name__ == "__main__":
    from . import server
    raise SystemExit(1 if repair_legacy(server) else 0)
