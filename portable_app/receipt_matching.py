"""Conferencia conservadora entre comprovantes e boletos; nao altera PDFs/DB.

Mesmo recebedor, valor e vencimento NAO sao identidade de uma cobranca.
Compara apenas identificadores de mesmo tipo presentes nos dois documentos.
EndToEndId identifica uma TRANSACAO, nao e o TXID da cobranca.
"""
from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import datetime
from pathlib import Path

MAX_SCAN_PAGES = 3
MAX_SCAN_TEXT = 85000


def pdf_text(data: bytes | Path) -> str:
    """Texto extraido do PDF sem executar OCR pesado sobre PDFs inteiros."""
    import fitz
    with (fitz.open(str(data)) if isinstance(data, Path)
          else fitz.open(stream=data, filetype="pdf")) as pdf:
        pages = []
        for n in range(min(len(pdf), MAX_SCAN_PAGES)):
            pages.append(pdf[n].get_text("text", sort=True) or "")
        return "\n".join(pages)[:MAX_SCAN_TEXT]


def receipt_text(data: bytes) -> str:
    """Use the PDF text first; bounded local OCR for genuinely scanned receipts."""
    text=pdf_text(data)
    if len(text.strip())>=60:
        return text
    # OCR is local and limited to the existing two-page, timeout-bounded reader.
    # A small in-memory cache avoids reading the same scan again at confirmation.
    import tempfile
    key=hashlib.sha256(data).hexdigest()
    with _RECEIPT_OCR_LOCK:
        if key in _RECEIPT_OCR_CACHE:
            return _RECEIPT_OCR_CACHE[key]
        try:
            import fitz
            with fitz.open(stream=data,filetype="pdf") as doc:
                if not any(doc[n].get_images() for n in range(min(len(doc),2))):
                    return text
            if __package__:
                from .ocr_hybrid import _read_scanned
            else:
                from ocr_hybrid import _read_scanned
            with tempfile.TemporaryDirectory(prefix="cc_receipt_") as folder:
                path=Path(folder)/"receipt.pdf"
                path.write_bytes(data)
                scanned=_read_scanned(path)
            if scanned and len(scanned.strip())>len(text.strip()):
                text=scanned[:MAX_SCAN_TEXT]
        except (ImportError,OSError,ValueError,RuntimeError):
            pass
        if len(_RECEIPT_OCR_CACHE)>=12:
            _RECEIPT_OCR_CACHE.pop(next(iter(_RECEIPT_OCR_CACHE)))
        _RECEIPT_OCR_CACHE[key]=text
    return text


from threading import Lock
_RECEIPT_OCR_LOCK=Lock()
_RECEIPT_OCR_CACHE={}


def _clean_text(value: object) -> str:
    t = unicodedata.normalize("NFKD", str(value or ""))
    return "".join(c for c in t if not unicodedata.combining(c)).upper()


def _digits(text: object) -> str:
    return re.sub(r"\D", "", str(text or ""))


def _bank_code(value: object) -> str:
    digits = _digits(value)
    return digits if len(digits) in (44, 47, 48) else ""


def _strong_pix(value: object) -> str:
    raw = re.sub(r"\s+", "", str(value or "")).upper()
    # PIX estatico e uma chave reutilizavel; nunca afirmar equivalencia.
    if raw.startswith("000201010212") and len(raw) >= 60:
        return raw
    return ""


def _pix_txid(payload: str) -> str:
    """Lê o TXID PIX do campo 62.05 apenas quando o EMV é bem formado."""
    raw = re.sub(r"\s+", "", str(payload or "")).upper()
    if not raw.startswith("000201"):
        return ""

    def decode_tlv(value: str) -> dict[str, list[str]]:
        fields: dict[str, list[str]] = {}
        pos = 0
        while pos + 4 <= len(value):
            tag, size = value[pos:pos+2], value[pos+2:pos+4]
            if not (tag.isdigit() and size.isdigit()):
                break
            pos += 4
            length = int(size)
            if pos + length > len(value):
                break
            fields.setdefault(tag, []).append(value[pos:pos+length])
            pos += length
        return fields

    fields = decode_tlv(raw)
    additional = fields.get("62", [""])[0]
    txid = decode_tlv(additional).get("05", [""])[0]
    clean = re.sub(r"[^A-Z0-9]", "", txid)
    return clean if 8 <= len(clean) <= 35 and clean not in ("NAOINFORMADO", "SEMID") else ""


def _receipt_facts(text: str) -> dict:
    """Read common bank layouts, including labels on a separate line."""
    normalized = _clean_text(text)

    def first(expression):
        found = re.search(expression, normalized, re.MULTILINE)
        return found.group(1).strip() if found else ""

    def date_br(raw):
        for fmt in ("%d/%m/%Y", "%d-%m-%Y", "%Y-%m-%d", "%d/%m/%y"):
            try:
                return datetime.strptime(raw, fmt).date().isoformat()
            except ValueError:
                pass
        return ""

    money = r"(\d{1,3}(?:\.\d{3})+,\d{2}|\d+,\d{2}|\d+\.\d{2})(?!\d)"
    def amounts(labels):
        return {round(float(x.replace(".", "").replace(",", ".") if "," in x else x), 2)
                for x in re.findall(r"(?m)^\s*(?:" + labels + r")\s*[:\-]?\s*(?:R\$\s*)?" + money, normalized)}
    values = amounts(r"VALOR (?:PAGO|DO PAGAMENTO|DA TRANSACAO|TRANSFERIDO|ENVIADO|TOTAL|LIQUIDO)|TOTAL PAGO")
    if not values:
        values = amounts(r"VALOR(?: DO PIX| DA TRANSFERENCIA| DO BOLETO)?")
    if not values:
        values = {round(float(x.replace(".", "").replace(",", ".") if "," in x else x), 2)
                  for x in re.findall(r"(?m)^\s*R\$\s*" + money + r"\s*$", normalized)}
    paid_value = next(iter(values)) if len(values) == 1 else None
    date_pattern = r"(\d{2}[/-]\d{2}[/-]\d{4}|\d{4}-\d{2}-\d{2}|\d{2}/\d{2}/\d{2})(?!\d)"
    recipient_block = first(r"(?ms)^\s*(?:DADOS (?:DE QUEM RECEBEU|DO RECEBEDOR|DO BENEFICIARIO|DO FAVORECIDO|DO DESTINATARIO)|QUEM RECEBEU|DESTINO)\s*:?\s*\n(.*?)(?=^\s*(?:DADOS (?:DE QUEM PAGOU|DO PAGADOR|DO REMETENTE)|QUEM PAGOU|ORIGEM)\b|\Z)")
    def in_block(expression):
        match = re.search(expression, recipient_block, re.MULTILINE)
        return match.group(1).strip() if match else ""
    recipient = (in_block(r"^\s*(?:NOME(?: COMPLETO|\s*/\s*RAZAO SOCIAL)?|RAZAO SOCIAL)\s*:?\s*([^\n]+)")
                 or first(r"^\s*(?:NOME (?:DO|DA) (?:BENEFICIARIO(?: FINAL)?|RECEBEDOR|FAVORECIDO|DESTINATARIO)|BENEFICIARIO FINAL|BENEFICIARIO|FAVORECIDO|RECEBEDOR|DESTINATARIO)\s*:?\s*([^\n]+)"))
    if recipient and re.match(r"^(?:CPF|CNPJ|DADOS|BANCO|INSTITUICAO|AGENCIA|CONTA|NOME)\b\s*:", recipient):
        recipient = ""
    document_pattern = r"((?:\d{2}\.?\d{3}\.?\d{3}/?\d{4}-?\d{2})|(?:\d{3}\.?\d{3}\.?\d{3}-?\d{2}))(?!\d)"
    doc = (in_block(r"^\s*(?:CPF\s*/\s*CNPJ|CNPJ\s*/\s*CPF|CPF|CNPJ)\s*:?\s*" + document_pattern)
           or first(r"^\s*(?:CPF\s*/\s*CNPJ|CNPJ|CPF)\s+(?:DO|DA)\s+(?:BENEFICIARIO|RECEBEDOR|FAVORECIDO|DESTINATARIO)\s*:?\s*" + document_pattern))
    pix_key = (in_block(r"^\s*CHAVE PIX\s*:?\s*([^\n]+)")
               or first(r"^\s*CHAVE PIX(?: DO RECEBEDOR| DO BENEFICIARIO)?\s*:\s*([^\n]+)"))
    return {
        "receipt_value": paid_value,
        "receipt_due": date_br(first(r"^\s*(?:DATA (?:DE|DO) )?VENCIMENTO\s*:?\s*" + date_pattern)),
        "payment_date": date_br(first(r"^\s*(?:DATA (?:DO DEBITO|DO PAGAMENTO|DA TRANSACAO|DA TRANSFERENCIA|DE PAGAMENTO)|PAGO EM|EFETUADO EM)\s*:?\s*" + date_pattern))
                        or date_br(first(r"^\s*" + date_pattern + r"\s*-")),
        "recipient": recipient,
        "recipient_document": _digits(doc),
        "recipient_pix": pix_key,
        "payer": first(r"\bDADOS DE QUEM PAGOU\s*\n\s*NOME\s*:\s*([^\n]+)"),
    }


def _labels(text: str) -> dict[str, set[str]]:
    """Busca SOMENTE codigos rotulados, para evitar false positives."""
    norm = _clean_text(text)
    found = {"boleto": set(), "pix": set(), "nosso_numero": set(),
             "txid": set(), "identifier": set(), "e2e": set()}
    lines = norm.splitlines()
    for number, line in enumerate(lines):
        text_line = " ".join(line.split())
        following = " ".join(lines[number + 1].split()) if number + 1 < len(lines) else ""
        if re.search(r"LINHA DIGITAVEL|CODIGO DE BARRAS|CODIGO DO BOLETO", text_line):
            for m in re.finditer(r"[0-9.\s-]{44,108}", text_line + " " + following):
                code = _bank_code(m.group(0))
                if code:
                    found["boleto"].add(code)
        if "000201010212" in text_line and len(text_line) < 1500:
            for m in re.finditer(r"000201010212\S{48,1000}", text_line):
                code = _strong_pix(m.group(0))
                if code:
                    found["pix"].add(code)
        # Ex.: comprovante Pix Bradesco: "Identificador: 070126...".
        # É identificador da cobrança no comprovante, não o EndToEndId.
        source = text_line + (" " + following if text_line.endswith(":") else "")
        m = re.search(
            r"^(?:IDENTIFICADOR(?:\s+DA\s+COBRANCA)?|ID DA COBRANCA)"
            r"\s*[:#-]\s*([A-Z0-9._/-]{8,60})(?![A-Z0-9])", source
        )
        if m:
            code = re.sub(r"[^A-Z0-9]", "", m.group(1))
            if code and not re.fullmatch(r"E\d{8}[A-Z0-9]{20,30}", code):
                found["identifier"].add(code)
        # Campo Bradesco "Número de controle" é E2E de transação;
        # permite detecção de comprovante duplicado, não identifica boleto.
        m = re.search(
            r"(?:NUMERO DE CONTROLE|END\s*TO\s*END|E2E|ID DA TRANSACAO)"
            r"\s*[:#-]\s*(E\d{8}[A-Z0-9]{20,30})\b", text_line
        )
        if m:
            found["e2e"].add(m.group(1))
        if re.search(r"NOSSO NUMERO", text_line):
            m = re.search(r"NOSSO NUMERO\s*[:#-]?\s*([A-Z0-9./-]{6,35})",
                          text_line + " " + following)
            if m:
                identifier = re.sub(r"[^A-Z0-9]", "", m.group(1))
                if len(_digits(identifier)) >= 5:
                    found["nosso_numero"].add(identifier)
        if re.search(r"\bTX\s*ID\b|\bTXID\b|ID DA COBRANCA", text_line):
            m = re.search(r"(?:TX\s*ID|TXID|ID DA COBRANCA)\s*[:#-]?\s*([A-Z0-9._-]{8,40})", text_line)
            if m:
                found["txid"].add(m.group(1).strip("._-"))
        # O identificador E2E da transacao e usado apenas para impedir
        # reaproveitar o MESMO pagamento. Nao se compara ao TXID do boleto.
        m = re.search(r"\bE[0-9]{8}[A-Z0-9]{20,30}\b", text_line)
        if m:
            found["e2e"].add(m.group(0))
    return found


def _account_codes(info: dict, *, include_pdf: bool = False) -> dict[str, set[str]]:
    codes = {"boleto": set(), "pix": set(), "nosso_numero": set(),
             "txid": set(), "identifier": set()}
    raw = str(info.get("codigo_pagamento") or "")
    bank = _bank_code(raw)
    pix = _strong_pix(raw)
    if bank:
        codes["boleto"].add(bank)
    if pix:
        codes["pix"].add(pix)
        txid = _pix_txid(pix)
        if txid:
            codes["txid"].add(txid)
            codes["identifier"].add(txid)
    # Códigos curtos exclusivos que aparecem no cadastro, como 26 dígitos.
    for value in re.findall(r"(?<![A-Z0-9])\d{20,35}(?![A-Z0-9])", raw.upper()):
        codes["identifier"].add(value)
    if include_pdf:
        filename = str(info.get("pdf_conta") or "").strip()
        if filename:
            try:
                raw_pdf = pdf_text(Path(filename))
                additional = _labels(raw_pdf)
                for key in codes:
                    codes[key].update(additional[key])
                # Encontrar IDs longos também sem rotulo, quando o texto
                # da guia traz o numero isolado no meio do documento.
                for number in re.findall(r"(?<!\d)\d{20,35}(?!\d)", raw_pdf):
                    codes["identifier"].add(number)
            except (OSError, ValueError, RuntimeError):
                pass
    return codes


def _same_details(a: dict, b: dict) -> bool:
    try:
        amount_equal = abs(float(a.get("valor") or 0) - float(b.get("valor") or 0)) < .005
    except (ValueError, TypeError):
        return False
    return bool(amount_equal and
                str(a.get("vencimento") or "")[:10] == str(b.get("vencimento") or "")[:10] and
                " ".join(_clean_text(a.get("fornecedor")).split()) ==
                " ".join(_clean_text(b.get("fornecedor")).split()))


def verify_receipt(receipt: bytes, selected: dict,
                   accounts: list[dict], past_proofs: list[str]) -> dict:
    """Retorna diagnostico; quem chama decide se exige confirmacao humana."""
    text = receipt_text(receipt)
    markers = _labels(text)
    digest = hashlib.sha256(receipt).hexdigest()
    for record in past_proofs:
        if "SHA256:" + digest in str(record or ""):
            return {"status": "conflict", "reason": "Este comprovante já foi usado em outro pagamento.",
                    "matched_account_id": None, "candidate_ids": [],
                    "manual_required": False, "sha256": digest, "e2e": ""}
    for e2e in markers["e2e"]:
        for record in past_proofs:
            if "E2E:" + e2e in str(record or ""):
                return {"status": "conflict", "reason": "Este identificador E2E já foi registrado em outro pagamento.",
                        "matched_account_id": None, "candidate_ids": [],
                        "manual_required": False, "sha256": digest, "e2e": e2e}
    selected_id = int(selected["id"])
    related = [a for a in accounts if _same_details(a, selected)]
    by_id = {int(a["id"]): a for a in accounts}
    # Primeiro, comparar com os identificadores digitados das contas,
    # mesmo quando valor, vencimento ou recebedor forem diferentes.
    matches = []
    for aid, account in by_id.items():
        codes = _account_codes(account, include_pdf=(
            aid == selected_id or
            (any(markers[k] for k in ("nosso_numero", "txid", "identifier")) and
             (_same_details(account, selected) or
              _clean_text(account.get("fornecedor")) == _clean_text(selected.get("fornecedor"))))
        ))
        common = [(k, code) for k in ("boleto", "pix", "nosso_numero", "txid", "identifier")
                  for code in (codes[k] & (markers[k] | (
                      markers["identifier"] if k == "txid" else set()
                  ))) if code]
        if common:
            matches.append((aid, common))
    ids = sorted(aid for aid, _ in matches)
    if len(ids) == 1:
        if ids[0] != selected_id:
            return {"status": "conflict",
                    "reason": "O identificador do comprovante corresponde à conta " +
                              str(ids[0]) + ", não à conta " + str(selected_id) + ".",
                    "matched_account_id": ids[0], "candidate_ids": ids,
                    "manual_required": False, "sha256": digest,
                    "e2e": sorted(markers["e2e"])[0] if markers["e2e"] else ""}
        return {"status": "verified", "reason": "Identificador de cobrança confirmado no boleto e no comprovante.",
                "matched_account_id": selected_id, "candidate_ids": ids,
                "manual_required": False, "sha256": digest,
                "e2e": sorted(markers["e2e"])[0] if markers["e2e"] else ""}
    if len(ids) > 1:
        warning = "O mesmo identificador apareceu em mais de uma conta. Selecione e confira manualmente."
        candidates = ids
    elif len(related) > 1:
        warning = ("Existem " + str(len(related)) +
                   " contas com mesmo recebedor, valor e vencimento; nenhum identificador exclusivo foi confirmado.")
        candidates = sorted(int(a["id"]) for a in related)
    else:
        warning = "O comprovante não apresenta identificador comparável ao boleto. Associação não verificada."
        candidates = [selected_id]
    return {"status": "ambiguous" if len(candidates) > 1 else "unverified",
            "reason": warning, "matched_account_id": None,
            "candidate_ids": candidates, "manual_required": len(candidates) > 1,
            "sha256": digest, "e2e": sorted(markers["e2e"])[0] if markers["e2e"] else ""}


def _darf_barcodes(text: str) -> set[str]:
    """Normaliza linha de arrecadação de 48 dígitos e código de barras de 44."""
    values: set[str] = set()
    for original in _clean_text(text).splitlines():
        line = original.strip()
        if not (line.startswith("8") or "CODIGO DE BARRAS" in line or
                "LINHA DIGITAVEL" in line):
            continue
        if ":" in line and not line.startswith("8"):
            line = line.split(":", 1)[1]
        pieces = re.findall(r"\d+", line)
        for start, fragment in enumerate(pieces):
            if not fragment.startswith("8") or len(fragment) < 10:
                continue
            digits = ""
            for part in pieces[start:]:
                digits += part
                if len(digits) == 44:
                    values.add(digits)
                if len(digits) == 48:
                    values.add("".join(digits[k:k+11] for k in (0, 12, 24, 36)))
                if len(digits) >= 48:
                    break
            break
    return values


def _darf_documents(text: str) -> set[str]:
    return {_digits(number) for number in re.findall(
        r"(?<!\d)\d{2}\.\d{2}\.\d{5}\.\d{7}-\d(?!\d)", _clean_text(text))}


def _darf_receipt_facts(text: str) -> dict:
    """Formato Bradesco: DARF numerado não contém recebedor nem vencimento."""
    norm = _clean_text(text)
    value = re.search(
        r"\bVALOR\s+TOTAL\s*:\s*(?:R\$\s*)?"
        r"(\d{1,3}(?:\.\d{3})*,\d{2}|\d+,\d{2})", norm)
    date_match = re.search(
        r"\bDATA DO PAGAMENTO\s*:\s*(\d{2}/\d{2}/\d{4})", norm)
    bank_id = re.search(
        r"(?m)^\s*NUMERO DE CONTROLE\s*:\s*(\d{8,25})\b", norm)
    payment_date = ""
    if date_match:
        try:
            payment_date = datetime.strptime(date_match.group(1), "%d/%m/%Y").date().isoformat()
        except ValueError:
            pass
    amount = (round(float(value.group(1).replace(".", "").replace(",", ".")), 2)
              if value else None)
    return {
        "receipt_type": "darf", "receipt_value": amount,
        "receipt_due": "", "payment_date": payment_date,
        "recipient": "", "payer": "",
        "payment_control": bank_id.group(1) if bank_id else "",
    }


def _eligible_darf(text: str, accounts: list[dict],
                   previous_proofs: list[str], digest: str) -> dict:
    """Seleciona todas as contas com o mesmo documento/código, sem quitar nenhuma."""
    facts = _darf_receipt_facts(text)
    base = {**facts, "matched_account_id": None, "candidate_ids": []}
    bank_id = facts["payment_control"]
    if any(("SHA256:" + digest in str(row or "") or
            (bank_id and "DARFCTRL:" + bank_id in str(row or "")))
           for row in previous_proofs):
        return {**base, "status": "conflict",
                "reason": "Este comprovante DARF já foi utilizado."}
    barcodes = _darf_barcodes(text)
    documents = _darf_documents(text)
    if facts["receipt_value"] is None or not (barcodes or documents):
        return {**base, "status": "unverified",
                "reason": "Não foi possível ler o valor e o código de barras "
                          "ou número de documento do DARF."}

    unpaid, paid = [], []
    for account in accounts:
        try:
            if abs(float(account.get("valor") or 0) - facts["receipt_value"]) >= .005:
                continue
        except (TypeError, ValueError):
            continue
        raw = str(account.get("codigo_pagamento") or "")
        account_barcodes = _darf_barcodes(raw)
        account_documents = _darf_documents(raw)
        if len(_digits(raw)) == 17 and not account_documents:
            account_documents.add(_digits(raw))
        pdf_name = str(account.get("pdf_conta") or "").strip()
        if pdf_name:
            try:
                account_text = pdf_text(Path(pdf_name))
                account_barcodes.update(_darf_barcodes(account_text))
                account_documents.update(_darf_documents(account_text))
            except (OSError, ValueError, RuntimeError):
                pass
        same_barcode = bool(barcodes & account_barcodes)
        same_document = bool(documents & account_documents)
        if ((barcodes and account_barcodes and not same_barcode) or
            (documents and account_documents and not same_document)):
            continue
        if same_barcode or same_document:
            (paid if account.get("is_paid") else unpaid).append(int(account["id"]))
    if unpaid:
        ids = sorted(set(unpaid))
        return {**base, "status": "eligible", "candidate_ids": ids,
                "reason": (str(len(ids)) + " conta(s) com número do DARF "
                           "ou código de barras correspondente. Confirme a escolhida.")}
    if paid:
        return {**base, "status": "conflict",
                "reason": "Somente contas já pagas correspondem a este DARF."}
    return {**base, "status": "unverified",
            "reason": "Nenhuma conta corresponde ao código de barras ou "
                      "número deste DARF. Nenhum PDF foi alterado."}


def _standard_name(value: object) -> str:
    """Normalize nomes do recebedor sem comparar só partes do nome."""
    return " ".join(re.sub(r"[^A-Z0-9]+", " ", _clean_text(value)).split())


def _name_tokens(value):
    tokens = _standard_name(value).split()
    suffixes = {"LTDA", "LIMITADA", "SA", "ME", "EPP", "EIRELI", "S", "A", "S/A"}
    while tokens and tokens[-1] in suffixes:
        tokens.pop()
    return [t for t in tokens if t not in {"DE", "DA", "DO", "DAS", "DOS", "E"}]


def _name_matches(left, right):
    a, b = _name_tokens(left), _name_tokens(right)
    if not a or not b:
        return False
    if a == b:
        return True
    # Abbreviation/truncation only with substantial corroborating tokens.
    # Never match just the first name or a generic shared word.
    if len(a) < 2 or len(b) < 2:
        return False
    short, long = sorted((a,b), key=len)
    if len(long)-len(short)>2:
        return False
    exact=0
    pos=0
    for token in short:
        while pos<len(long):
            candidate=long[pos]
            pos+=1
            if token==candidate:
                exact+=int(len(token)>=3)
                break
            if len(token)>=3 and candidate.startswith(token):
                break
            if len(token)==1 and candidate.startswith(token):
                break
        else:
            return False
    return exact>=2


def _canonical_barcodes(values):
    output=set()
    for raw in values:
        code=_bank_code(raw)
        if not code:
            continue
        output.add(code)
        if len(code)==47:
            output.add(code[:4]+code[32]+code[33:47]+code[4:9]+code[10:20]+code[21:31])
        elif len(code)==48 and code.startswith("8"):
            output.add("".join(code[k:k+11] for k in (0,12,24,36)))
    return output


def _pix_key(value):
    raw=str(value or "").strip().lower()
    if "@" in raw or re.fullmatch(r"[a-f0-9-]{36}",raw):
        return raw
    if re.fullmatch(r"[+\d().\s-]+",raw):
        return _digits(raw)
    return ""


def _eligible_standard(text, accounts, past_proofs, digest):
    facts = _receipt_facts(text)
    markers = _labels(text)
    e2es = sorted(markers["e2e"])
    base = {**facts, "candidate_ids": [], "matched_account_id": None, "candidate_reasons": {}}
    if any("SHA256:" + digest in str(old or "") or
           any("E2E:" + e in str(old or "") for e in e2es) for old in past_proofs):
        return {**base,"status":"conflict","reason":"Este comprovante ou transação já foi registrado."}
    value=facts["receipt_value"]
    due=facts["receipt_due"]
    receipt_codes=_canonical_barcodes(markers["boleto"])
    charge_keys=("pix","nosso_numero","txid","identifier")
    exact=[]
    compatible=[]
    for account in accounts:
        aid=int(account["id"])
        codes=_account_codes(account)
        def charge_match(codes):
            return (bool(receipt_codes & _canonical_barcodes(codes["boleto"])) or
                    any(codes[k] & markers[k] for k in charge_keys) or
                    bool(codes["txid"] & markers["identifier"]))
        strong=charge_match(codes)
        try:
            amount_ok=value is not None and abs(round(float(account.get("valor") or 0),2)-value)<.005
        except (TypeError,ValueError):
            amount_ok=False
        date_ok=not due or str(account.get("vencimento") or "")[:10]==due
        name_ok=any(_name_matches(facts["recipient"],name) for name in (account.get("fornecedor"),account.get("funcionario_nome")))
        doc=facts["recipient_document"]
        raw_doc=str(account.get("documento") or "")
        account_keys={_pix_key(account.get("codigo_pagamento")), _pix_key(account.get("pix_padrao"))}-{""}
        doc_ok=bool(doc and (doc==_digits(raw_doc) or doc in account_keys))
        key=_pix_key(facts["recipient_pix"])
        pix_ok=bool(key and key in account_keys)
        if not strong and amount_ok and any(markers[k] for k in ("nosso_numero","txid","identifier","boleto")):
            # Only inspect PDFs of plausible candidates; avoid scanning whole storage.
            # Mesmo sem nome ou vencimento no comprovante, o valor exato
            # delimita os PDFs locais que podem conter o identificador.
            codes=_account_codes(account,include_pdf=True)
            strong=charge_match(codes)
        if strong:
            exact.append((account,amount_ok,date_ok))
            continue
        # Explicitly different charge barcodes must not be treated as eligible.
        known_barcodes=_canonical_barcodes(codes["boleto"])
        if receipt_codes and known_barcodes and not receipt_codes.intersection(known_barcodes):
            continue
        if any(markers[k] and codes[k] and not (markers[k]&codes[k]) for k in ("pix","txid","nosso_numero")):
            continue
        if markers["identifier"] and codes["txid"] and not (markers["identifier"]&codes["txid"]):
            continue
        if doc and raw_doc and re.fullmatch(r"[\d./\s-]+",raw_doc) and len(_digits(raw_doc)) in (11,14) and not doc_ok and not pix_ok:
            continue
        if amount_ok and date_ok and (name_ok or doc_ok or pix_ok):
            reason="Valor e "+("CPF/CNPJ do recebedor" if doc_ok else "chave Pix" if pix_ok else "nome do recebedor")
            reason+=(" e vencimento" if due else " — vencimento ausente no comprovante")
            compatible.append((account,reason))
    if exact:
        matches=[(a,"Identificador da cobrança"+(" e valor" if value is not None else "")) for a,ok,dok in exact if (ok or value is None) and dok]
        if not matches:
            return {**base,"status":"conflict","reason":"Identificador localizado, mas valor ou vencimento diverge. Confira o documento."}
    else:
        matches=compatible
    unpaid=[(int(a["id"]),reason) for a,reason in matches if not a.get("is_paid")]
    if unpaid:
        return {**base,"status":"eligible","candidate_ids":sorted(a for a,_ in unpaid),
                "candidate_reasons":{str(a):reason for a,reason in unpaid},
                "reason":"Confira os dados e escolha a conta. Nenhum pagamento foi registrado."}
    if matches:
        return {**base,"status":"conflict","reason":"Somente contas já pagas correspondem a estes dados."}
    missing=[label for label,key in (("valor","receipt_value"),("recebedor","recipient")) if facts.get(key) is None or facts.get(key)==""]
    return {**base,"status":"unverified","reason":("Não foi possível ler: "+", ".join(missing)+". " if missing else "")+
            "Nenhuma conta corresponde aos dados disponíveis."}


def money_cents(value):
    from decimal import Decimal, InvalidOperation
    try:
        d=Decimal(str(value))
        if d.is_finite() and d>0 and d==d.quantize(Decimal("0.01")):
            return int(d*100)
    except (InvalidOperation,ValueError,TypeError,OverflowError):
        pass
    return None


def staff_combinations(text, accounts, employees, report):
    """Only a registered, uniquely identified employee; exact cents, bounded search."""
    if report["status"]!="unverified" or not employees:
        return report
    facts=_receipt_facts(text)
    target=money_cents(facts["receipt_value"])
    markers=_labels(text)
    if not target or any(markers[k] for k in ("boleto","pix","nosso_numero","txid")):
        return report
    name=facts["recipient"]
    key=_pix_key(facts["recipient_pix"])
    doc=facts["recipient_document"]
    strong=[p for p in employees if _pix_key(p.get("chave_pix")) in {k for k in (key,doc) if k}]
    named=[p for p in employees if _name_matches(name,p.get("nome"))]
    matches=strong or named
    if len(matches)!=1:
        return report
    employee=matches[0]
    if strong and named and all(p["id"]!=employee["id"] for p in named):
        return report
    eid=int(employee["id"])
    pool=[]
    for a in accounts:
        if a.get("is_paid"):
            continue
        linked=a.get("funcionario_id")
        # Explicit ID wins; unlinked accounts require exact unique registered name.
        if linked is not None:
            if int(linked)!=eid:
                continue
        else:
            if _standard_name(a.get("fornecedor"))!=_standard_name(employee["nome"]):
                continue
            if sum(_standard_name(p.get("nome"))==_standard_name(employee["nome"]) for p in employees)!=1:
                continue
        cents=money_cents(a.get("valor"))
        if cents:
            pool.append((int(a["id"]),cents,str(a.get("vencimento") or "")))
    if not pool:
        return {**report,"reason":"Funcionário identificado, mas não há contas em aberto vinculadas. Confira se falta cadastrar o pagamento."}
    if target<=max(c for _,c,_ in pool):
        return {**report,"reason":"Funcionário identificado, mas o comprovante não supera todas as contas individuais. Confira se falta cadastrar a conta; nenhuma baixa sugerida."}
    if sum(c for _,c,_ in pool)<target:
        return {**report,"reason":"O total em aberto do funcionário é menor que o comprovante. Confira se falta cadastrar alguma conta."}
    pool.sort(key=lambda a:(a[2],a[0]))
    # Keep up to eight alternatives per sum. Never round or approximate.
    sums={0:[()]}
    limited=False
    for aid,cents,_ in pool:
        for total,groups in [(t,tuple(g)) for t,g in sums.items()]:
            new=total+cents
            if new>target:
                continue
            if new not in sums and len(sums)>=20000:
                limited=True
                continue
            destination=sums.setdefault(new,[])
            for group in groups:
                candidate=group+(aid,)
                if len(destination)<8 and candidate not in destination:
                    destination.append(candidate)
        if len(sums)>=20000:
            limited=True
            break
    alternatives=[list(g) for g in sums.get(target,[]) if 2<=len(g)<=20]
    if not alternatives and not limited:
        return {**report,"reason":"Funcionário identificado, mas nenhuma combinação de contas em aberto soma exatamente o valor do comprovante."}
    return {**report,"status":"compound","employee_id":eid,"employee_name":employee["nome"],
            "candidate_ids":[a[0] for a in pool],"combinations":alternatives,
            "candidate_amounts":{str(a):c for a,c,_ in pool},"target_cents":target,
            "search_limited":limited,
            "reason":"Pagamento composto de funcionário. Confira a combinação ou ajuste a seleção até o total coincidir."}


def eligible_receipt_accounts(receipt: bytes, accounts: list[dict], past_proofs: list[str], employees=None) -> dict:
    """Search by charge identity first, then corroborated metadata; always human confirmation."""
    text=receipt_text(receipt)
    digest=hashlib.sha256(receipt).hexdigest()
    if re.search(r"COMPROVANTE\s+DE\s+PAGAMENTO\s+DARF\b",_clean_text(text)):
        return _eligible_darf(text,accounts,past_proofs,digest)
    report=_eligible_standard(text,accounts,past_proofs,digest)
    return staff_combinations(text,accounts,employees or [],report)


def discover_receipt(receipt: bytes, accounts: list[dict],
                     past_proofs: list[str]) -> dict:
    """Escolhe sozinho a conta SOMENTE com identificador único da cobrança."""
    text = receipt_text(receipt)
    markers = _labels(text)
    facts = _receipt_facts(text)
    digest = hashlib.sha256(receipt).hexdigest()
    e2e_ids = sorted(markers["e2e"])
    has_charge_id = any(markers[k] for k in
                        ("identifier", "txid", "boleto", "nosso_numero", "pix"))
    base = {**facts, "identifier_found": bool(has_charge_id),
            "matched_account_id": None, "candidate_ids": []}
    for record in past_proofs:
        if ("SHA256:" + digest in str(record or "")
                or any("E2E:" + e2e in str(record or "") for e2e in e2e_ids)):
            return {**base, "status": "conflict",
                    "reason": "Este comprovante ou transação já foi registrado."}

    matches = []
    for account in accounts:
        codes = _account_codes(account, include_pdf=bool(
            markers["nosso_numero"] or markers["identifier"] or markers["txid"]
        ))
        common = any(codes[k] & markers[k] for k in
                     ("boleto", "pix", "nosso_numero", "txid", "identifier"))
        # O recibo chama TXID de "Identificador"; o boleto pode usar "TXID".
        common = common or bool(codes["txid"] & markers["identifier"])
        if common:
            matches.append(account)
    ids = sorted({int(a["id"]) for a in matches})
    if len(ids) == 1:
        found = next(a for a in matches if int(a["id"]) == ids[0])
        if found.get("is_paid"):
            return {**base, "status": "conflict",
                    "reason": "O identificador aponta para uma conta já paga."}
        if facts["receipt_value"] is not None:
            try:
                amount = round(float(found.get("valor") or 0), 2)
            except (TypeError, ValueError):
                amount = None
            if amount != facts["receipt_value"]:
                return {**base, "status": "conflict",
                        "reason": "Identificador coincidente, mas o valor da cobrança é diferente."}
        if facts["receipt_due"] and str(found.get("vencimento") or "")[:10] != facts["receipt_due"]:
            return {**base, "status": "conflict",
                    "reason": "Identificador coincidente, mas o vencimento é diferente."}
        return {**base, "status": "verified",
                "reason": "Correspondência exclusiva pelo identificador da cobrança.",
                "matched_account_id": ids[0], "candidate_ids": ids}
    if len(ids) > 1:
        return {**base, "status": "ambiguous",
                "reason": "O identificador aparece em mais de uma conta.",
                "candidate_ids": ids}

    return {**base, "status": "unverified",
            "reason": ("O identificador do comprovante foi lido, mas não existe "
                       "correspondência nas cobranças cadastradas." if has_charge_id else
                       "Não foi possível ler um identificador de cobrança neste PDF.")}
