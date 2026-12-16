"""Controle de Contas portátil: servidor HTTP estritamente local.

Funciona em paralelo com o desktop instalado, sobre o MESMO banco SQLite,
sem PySide6, sem instalação, sem importação do UI legado nem migração de dados.
"""
from __future__ import annotations

import hashlib
import json
import math
import mimetypes
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import webbrowser
from contextlib import closing, contextmanager
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
# VPS pode apontar para volume persistente; Windows mantém caminho original.
APP_DIR = Path(os.environ.get("CONTAS_APP_DIR") or
               (Path(os.environ.get("LOCALAPPDATA") or
                     str(Path.home() / "AppData" / "Local")) / "ControleContas"))
DB_PATH = APP_DIR / "data" / "controle_contas.db"
WEB_DIR = Path(__file__).resolve().parent
MOBILE_DIR = ROOT / "cloud_mobile" / "public"
ICONS_DIR = ROOT / "source_current" / "assets" / "ui_icons"
HOST = os.environ.get("CONTAS_PORTABLE_HOST", "127.0.0.1")
PORT = int(os.environ.get("CONTAS_PORTABLE_PORT", "8767"))
TOKEN = secrets.token_urlsafe(32)
LOCK = threading.RLock()
PENDING: dict[str, tuple[int, float]] = {}
PENDING_BATCH: dict[str, tuple[list[int], float]] = {}
BACKUP_DONE = False
LEARNING_LOCK = threading.RLock()
LEARNING_WAKE = threading.Event()
try:
    SOURCE_REVISION = subprocess.check_output(
        ["git", "-C", str(ROOT), "rev-parse", "HEAD"],
        encoding="utf-8", stderr=subprocess.DEVNULL, timeout=5
    ).strip()
except (OSError, subprocess.SubprocessError):
    SOURCE_REVISION = "indisponivel"

if __package__:
    from . import pdf_intelligence, pdf_workflows, sync_runtime, ai_assist, receipt_matching, mobile_vps, r2_bridge, pdf_clipboard, excel_export, receipt_images, holerites, windows_reconcile
else:
    import pdf_intelligence
    import pdf_workflows
    import sync_runtime
    import ai_assist
    import receipt_matching
    import mobile_vps
    import r2_bridge
    import pdf_clipboard
    import excel_export
    import receipt_images
    import holerites
    import windows_reconcile
# Sign in with ChatGPT (cliente OSS) exige callback loopback em
# 127.0.0.1. No site HTTPS da VPS, o Windows encaminha temporariamente a
# porta 1455 pelo tunel SSH para a porta privada 18769 da propria VPS.
# NUNCA usar 0.0.0.0 ou o dominio publico como redirect_uri deste fluxo.
GPT_CALLBACK = (
    "http://127.0.0.1:1455/auth/callback"
    if os.environ.get("CONTAS_PUBLIC_ORIGIN", "").startswith("https://")
    else f"http://127.0.0.1:{PORT}/auth/callback"
)
AI_ASSIST = ai_assist.ChatGPTAssist(APP_DIR, callback=GPT_CALLBACK)


FIELDS = ("fornecedor", "documento", "pagador", "referencia", "valor",
          "vencimento", "codigo_pagamento", "tipo_pagamento", "observacoes")
TEXT_FIELDS = tuple(x for x in FIELDS if x != "valor")


def stamp() -> str:
    return datetime.now().isoformat(timespec="seconds")


@contextmanager
def connection(write: bool = False):
    if not DB_PATH.is_file():
        raise FileNotFoundError("Banco local não encontrado. Instale ou recupere os dados existentes primeiro.")
    if write:
        before_first_write_backup()
    uri = DB_PATH.resolve().as_uri() + ("?mode=rw" if write else "?mode=ro")
    conn = sqlite3.connect(uri, uri=True, timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=15000")
        if not write:
            conn.execute("PRAGMA query_only=ON")
        yield conn
        if write:
            conn.commit()
    except Exception:
        if write:
            conn.rollback()
        raise
    finally:
        conn.close()


def before_first_write_backup():
    global BACKUP_DONE
    with LOCK:
        if BACKUP_DONE:
            return
        directory = APP_DIR / "backups"
        directory.mkdir(parents=True, exist_ok=True)
        name = ("antes_portatil_" + datetime.now().strftime("%Y%m%d_%H%M%S")
                + "_" + secrets.token_hex(3) + ".db")
        destination = directory / name
        # sqlite3.Connection.__exit__ confirma/reverte transações, mas NÃO
        # fecha a conexão. No Windows, isso mantém o .db temporário bloqueado.
        try:
            with closing(sqlite3.connect(
                DB_PATH.resolve().as_uri() + "?mode=ro", uri=True, timeout=15
            )) as source:
                with closing(sqlite3.connect(destination, timeout=15)) as target:
                    source.backup(target)
                    target.commit()
                    result = target.execute("PRAGMA integrity_check").fetchone()
                    if not result or result[0] != "ok":
                        raise RuntimeError("Backup do banco não passou na verificação.")
        except Exception:
            destination.unlink(missing_ok=True)
            raise
        BACKUP_DONE = True


def activity_map():
    path = APP_DIR / "cloud_activity.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return {int(r["account_id"]): r for r in raw.get("activities", [])}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def status(due, paid):
    if paid and str(paid).strip():
        return "Paga"
    try:
        days = (date.fromisoformat(str(due)[:10]) - date.today()).days
        return "Vencida" if days <= 0 else "Próxima" if days <= 5 else "Em dia"
    except (ValueError, TypeError):
        return "Em dia"


ACCOUNT_SCOPE_DEFAULTS = {"main": "Principal", "gestao01": "01 Gestão de Ativos"}


def account_scope_labels(conn):
    labels = dict(ACCOUNT_SCOPE_DEFAULTS)
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='account_scope_labels'").fetchone():
        for row in conn.execute("SELECT scope_id,label FROM account_scope_labels"):
            if row["scope_id"] in labels:
                labels[row["scope_id"]] = row["label"]
    return labels


def rename_account_scope(data):
    scope = data.get("scope_id")
    name = data.get("label")
    if not isinstance(scope, str) or scope not in ACCOUNT_SCOPE_DEFAULTS:
        raise ValueError("Aba inválida.")
    if not isinstance(name, str):
        raise ValueError("Informe um nome válido.")
    name = name.strip()
    if not name or len(name) > 80 or any(ord(c) < 32 for c in name):
        raise ValueError("Informe um nome de 1 a 80 caracteres.")
    with LOCK, connection(write=True) as conn:
        conn.execute("BEGIN IMMEDIATE")
        labels = account_scope_labels(conn)
        if data.get("previous") != labels[scope]:
            raise ValueError("O nome da aba mudou. Atualize antes de renomear.")
        if any(k != scope and v.casefold() == name.casefold() for k,v in labels.items()):
            raise ValueError("Já existe uma aba com esse nome.")
        conn.execute("""CREATE TABLE IF NOT EXISTS account_scope_labels(
            scope_id TEXT PRIMARY KEY, label TEXT NOT NULL)""")
        conn.execute("""INSERT INTO account_scope_labels(scope_id,label) VALUES(?,?)
            ON CONFLICT(scope_id) DO UPDATE SET label=excluded.label""",(scope,name))
        labels[scope] = name
    return {"scope_labels": labels}


def send_history_exists(conn):
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='account_send_history'").fetchone())


def ensure_send_history(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS account_send_history(
        id INTEGER PRIMARY KEY AUTOINCREMENT, account_id INTEGER NOT NULL,
        sent_at TEXT NOT NULL, origin TEXT NOT NULL)""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_account_send_history ON account_send_history(account_id,id)")


def preserve_legacy_send(conn, aid, previous):
    ensure_send_history(conn)
    previous = str(previous or "").strip()
    if previous and not conn.execute("SELECT 1 FROM account_send_history WHERE account_id=? AND sent_at=?", (aid,previous)).fetchone():
        conn.execute("INSERT INTO account_send_history(account_id,sent_at,origin) VALUES(?,?,'legacy')",(aid,previous))


def record_send(conn, aid, now, origin):
    info = account(conn, aid)
    if conn.execute("SELECT 1 FROM pagamentos WHERE conta_id=? AND TRIM(COALESCE(data_pagamento,''))<>''",(aid,)).fetchone():
        raise ValueError("Conta já paga. Não é possível enviá-la novamente.")
    preserve_legacy_send(conn,aid,info.get("enviado_pagamento_em"))
    conn.execute("INSERT INTO account_send_history(account_id,sent_at,origin) VALUES(?,?,?)",(aid,now,origin))


def send_timestamp(value):
    try:
        return datetime.fromisoformat(str(value).replace("Z","+00:00")).timestamp()
    except (ValueError,TypeError,OverflowError,OSError):
        return float("-inf")


def staff_send_events(conn):
    # O registro idempotente do motor é a prova de envio confirmado,
    # inclusive para pagamentos gerados antes da criação da coluna visual.
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='staff_payment_operations'").fetchone():
        return {}
    result={}
    for row in conn.execute("SELECT signature,created_at FROM staff_payment_operations ORDER BY created_at,operation"):
        try:
            signature=json.loads(row["signature"])
            if not isinstance(signature,list) or not signature or not all(
                    isinstance(item,list) and len(item) in (3,4) and type(item[0]) is int
                    and item[0]>0 for item in signature):
                continue  # Exclui operações de restauração de reservas antigas.
            sent=datetime.fromisoformat(row["created_at"])
            # CURRENT_TIMESTAMP do SQLite é UTC, não o horário local da VPS.
            sent_at=sent.isoformat() if sent.tzinfo else sent.isoformat()+"+00:00"
        except (ValueError,TypeError):
            continue
        for aid in {item[0] for item in signature}:
            result.setdefault(aid,[]).append({"sent_at":sent_at,"origin":"staff"})
    return result


def latest_send_events(conn):
    staff=staff_send_events(conn)
    result={}
    if send_history_exists(conn):
        for row in conn.execute("""
            SELECT h.account_id,h.sent_at,h.origin FROM account_send_history h
            JOIN (SELECT account_id,origin,MAX(id) AS last_id FROM account_send_history
                  GROUP BY account_id,origin) latest ON h.id=latest.last_id
        """):
            aid=int(row["account_id"])
            if row["origin"]=="staff" and aid in staff:
                continue  # O mesmo envio já consta no registro de operações.
            if aid not in result or send_timestamp(row["sent_at"])>send_timestamp(result[aid]["sent_at"]):
                result[aid]=dict(row)
    for aid,events in staff.items():
        newest=max(events,key=lambda e:send_timestamp(e["sent_at"]))
        if aid not in result or send_timestamp(newest["sent_at"])>=send_timestamp(result[aid]["sent_at"]):
            result[aid]=newest
    return result


def send_history(conn, aid):
    info=account(conn,aid)
    events=[dict(r) for r in conn.execute("SELECT sent_at,origin FROM account_send_history WHERE account_id=? ORDER BY id DESC",(aid,))] if send_history_exists(conn) else []
    staff=staff_send_events(conn).get(aid,[])
    if staff:
        # Ambos os registros são gravados na mesma transação nos envios novos.
        # Usar o ledger confirmado como fonte única dos envios de funcionários.
        events=[e for e in events if e["origin"]!="staff"]+staff
    previous=str(info.get("enviado_pagamento_em") or "").strip()
    if previous and not any(send_timestamp(e["sent_at"])==send_timestamp(previous) for e in events):
        events.append({"sent_at":previous,"origin":"legacy"})
    confirmed={send_timestamp(e["sent_at"]) for e in events if e["origin"]!="legacy"}
    events=[e for e in events if e["origin"]!="legacy" or send_timestamp(e["sent_at"]) not in confirmed]
    events.sort(key=lambda e:send_timestamp(e["sent_at"]),reverse=True)
    return {"events":events}


def send_age_seconds(value):
    try:
        sent=datetime.fromisoformat(str(value).replace("Z","+00:00"))
        now=datetime.now(sent.tzinfo) if sent.tzinfo else datetime.now()
        return max(0,(now-sent).total_seconds())
    except (ValueError,TypeError,OverflowError):
        return None


def list_accounts():
    with connection() as conn:
        rows = conn.execute(
            "SELECT c.id,c.fornecedor,c.documento,c.pagador,c.referencia,"
            "c.valor,c.vencimento,c.codigo_pagamento,c.tipo_pagamento,"
            "c.observacoes,c.enviado_pagamento_em,c.pdf_conta,"
            "p.data_pagamento,p.valor_pago,p.pdf_comprovante "
            "FROM contas c LEFT JOIN pagamentos p ON p.id=("
            "SELECT p2.id FROM pagamentos p2 WHERE p2.conta_id=c.id "
            "ORDER BY p2.id DESC LIMIT 1) "
            "ORDER BY CASE WHEN p.id IS NULL THEN 0 ELSE 1 END,"
            "c.vencimento ASC,c.id DESC"
        ).fetchall()
    # Um pagamento confirmado em qualquer registro torna a conta paga,
    # mesmo se um registro posterior estiver incompleto.
    with connection() as conn:
        paid_ids = {int(x[0]) for x in conn.execute(
            """SELECT DISTINCT conta_id FROM pagamentos
               WHERE data_pagamento IS NOT NULL AND TRIM(data_pagamento)<>''"""
        )}
    with connection() as conn:
        payroll_links = holerites.linked_accounts(conn)
        scope_labels = account_scope_labels(conn)
        latest_sends = latest_send_events(conn)
    activities = activity_map()
    output = []
    # A single remote inventory per response, even during a network outage.
    remote_ids = None
    for row in rows:
        item = dict(row)
        pdf = str(item.pop("pdf_conta") or "")
        receipt = str(item.pop("pdf_comprovante") or "")
        item["status"] = ("Paga" if int(item["id"]) in paid_ids else
                          status(item["vencimento"], item["data_pagamento"]))
        local_available = bool(pdf and Path(pdf).is_file())
        # PDFs pagos também permanecem no R2, conforme a política atual.
        if not local_available and remote_ids is None:
            try:
                remote_ids = r2_bridge.existing_ids()
            except r2_bridge.R2Unavailable:
                remote_ids = set()
        item["has_pdf"] = local_available or int(item["id"]) in (remote_ids or ())
        item["has_receipt"] = bool(receipt and Path(receipt).is_file())
        payroll = payroll_links.get(int(item["id"]))
        item["holerite"] = bool(payroll)
        item["holerite_sugerido"] = (not payroll and holerites.guess_existing(item))
        item["funcionario_id"] = payroll["funcionario_id"] if payroll else None
        item["funcionario_nome"] = payroll["funcionario_nome"] if payroll else ""
        item["pix_padrao"] = payroll["pix_padrao"] if payroll else ""
        item["competencia"] = payroll["competencia"] if payroll else ""
        item["suggested_at"] = activities.get(item["id"], {}).get("suggested_at")
        # A coluna legada preserva o primeiro envio; o relógio visual usa o último.
        active_send = str(item.get("enviado_pagamento_em") or "").strip()
        known_send=latest_sends.get(item["id"],{}).get("sent_at") or ""
        item["last_sent_at"] = max((known_send,active_send),key=send_timestamp) if active_send else ""
        item["send_age_seconds"] = send_age_seconds(item["last_sent_at"]) if item["status"]!="Paga" and active_send else None
        item["has_send_history"] = bool(active_send or item["id"] in latest_sends)
        output.append(item)
    return {"accounts": output, "db_available": True, "count": len(output), "scope_labels": scope_labels}


def export_account_rows(ids):
    """Export only selected financial fields, without checking PDFs or R2."""
    with connection() as conn:
        latest=latest_send_events(conn)
        catalog={}
        for offset in range(0,len(ids),500):
            chunk=ids[offset:offset+500]
            placeholders=",".join("?" for _ in chunk)
            rows=conn.execute(f"""SELECT c.id,c.fornecedor,c.observacoes,c.vencimento,c.valor,c.enviado_pagamento_em,
                EXISTS(SELECT 1 FROM pagamentos p WHERE p.conta_id=c.id
                       AND TRIM(COALESCE(p.data_pagamento,''))<>'') AS paid
                FROM contas c WHERE c.id IN ({placeholders})""",chunk)
            for row in rows:
                item=dict(row)
                item["status"]="Paga" if item.pop("paid") else status(item["vencimento"],None)
                active=str(item.get("enviado_pagamento_em") or "").strip()
                known=latest.get(item["id"],{}).get("sent_at") or ""
                item["last_sent_at"]=max((active,known),key=send_timestamp) if active else ""
                catalog[item["id"]]=item
    if any(aid not in catalog for aid in ids):
        raise ApiError(409,"A lista mudou. Atualize a página e exporte novamente.")
    return [catalog[aid] for aid in ids]


def account(conn, account_id: int):
    row = conn.execute("SELECT * FROM contas WHERE id=?", (account_id,)).fetchone()
    if row is None:
        raise LookupError("Conta não encontrada.")
    return dict(row)


def normalize(data: dict):
    payload = {}
    for key in TEXT_FIELDS:
        value = str(data.get(key) or "").strip()
        if len(value) > (3000 if key == "observacoes" else 500):
            raise ValueError(f"Campo {key} excede o tamanho permitido.")
        payload[key] = value
    if not payload["fornecedor"]:
        raise ValueError("Informe o fornecedor.")
    try:
        amount = round(float(str(data.get("valor") or 0).replace(",", ".")), 2)
    except ValueError as exc:
        raise ValueError("Valor inválido.") from exc
    if not math.isfinite(amount) or amount <= 0:
        raise ValueError("O valor deve ser maior que zero.")
    payload["valor"] = amount
    due = payload["vencimento"]
    try:
        date.fromisoformat(due)
    except ValueError as exc:
        raise ValueError("Informe um vencimento válido.") from exc
    return payload


def create_account(data):
    values = normalize(data)
    with LOCK, connection(write=True) as conn:
        pdf_workflows.check_duplicate_fields(conn, values)
        columns = ",".join(FIELDS)
        placeholders = ",".join("?" for _ in FIELDS)
        record = conn.execute(
            f"INSERT INTO contas ({columns},criado_em,atualizado_em) "
            f"VALUES ({placeholders},?,?)",
            [values[c] for c in FIELDS] + [stamp(), stamp()],
        )
        result_id = int(record.lastrowid)
        holerites.assign(conn, result_id, data)
        return result_id


def get_document_folder():
    base = _pasta_documentos_configurada()
    return {"configured": bool(base), "folder": str(base) if base else ""}


def set_document_folder(data):
    raw = str(data.get("folder") or "").strip()
    if not raw or len(raw) > 700:
        raise ValueError("Informe um caminho de pasta válido.")
    folder = Path(raw).expanduser()
    if not folder.is_absolute():
        raise ValueError("A pasta precisa ser um caminho completo do Windows.")
    if re.fullmatch(r"BOLETOS\s+\d{4}", folder.name, flags=re.IGNORECASE):
        folder = folder.parent
    # Não criar arquivos de conta nesta operação, somente guardar o destino.
    if not folder.is_dir():
        raise FileNotFoundError("A pasta informada não existe no computador.")
    try:
        test = folder / ("._teste_escrita_" + secrets.token_hex(4))
        with test.open("x", encoding="utf-8") as stream:
            stream.write("ok")
        test.unlink()
    except OSError as exc:
        raise ValueError("Sem permissão para gravar na pasta escolhida.") from exc
    config = APP_DIR / "config_documentos.json"
    APP_DIR.mkdir(parents=True, exist_ok=True)
    tmp = config.with_suffix(".tmp")
    try:
        tmp.write_text(
            json.dumps({"pasta_base": str(folder)}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp, config)
    finally:
        tmp.unlink(missing_ok=True)
    return {"folder": str(folder), "configured": True}



# Aprender somente campos efetivamente conferidos pelo usuario. Nao criar
# regras para dados ausentes no PDF, e nao anunciar aprendizado silenciosamente.
LEARNING_FIELDS = {
    "fornecedor": "recebedor", "pagador": "pagador", "referencia": "referencia",
    "valor": "valor", "vencimento": "vencimento",
    "codigo_pagamento": "codigo_pagamento",
}
LEARNING_LABELS = {
    "recebedor": "Fornecedor", "pagador": "Pagador", "referencia": "Referência",
    "valor": "Valor", "vencimento": "Vencimento",
    "codigo_pagamento": "PIX / linha digitável",
}


def _learning_differences(final: dict, previous: dict) -> set[str]:
    changes = set()
    for column, field in LEARNING_FIELDS.items():
        latest = final.get(column)
        if latest in (None, "", 0):
            continue
        earlier = previous.get(column)
        if column == "valor":
            try:
                if abs(float(latest) - float(earlier or 0)) < 0.005:
                    continue
            except (TypeError, ValueError):
                pass
        elif column == "codigo_pagamento":
            if re.sub(r"[^a-zA-Z0-9]", "", str(latest)).casefold() == re.sub(
                r"[^a-zA-Z0-9]", "", str(earlier or "")
            ).casefold():
                continue
        elif " ".join(str(latest).split()).casefold() == " ".join(str(earlier or "").split()).casefold():
            continue
        changes.add(field)
    return changes


def _learn_reviewed_pdf(pdf_path: Path, final: dict, predicted: dict,
                        *, required: set[str] | None = None) -> tuple[dict, str]:
    """Nunca desmancha conta salva quando o aprendizado nao identifica a correcao."""
    expected = _learning_differences(final, predicted) if required is None else required
    try:
        with LEARNING_LOCK:
            learned = pdf_intelligence.learn_from_confirmed(pdf_path, final, predicted)
        if not isinstance(learned, dict):
            raise RuntimeError("O motor nao devolveu o resultado do aprendizado.")
    except Exception as exc:
        return {}, "Conta salva, mas o OCR não conseguiu aprender: " + str(exc)
    if learned.get("learned") is False:
        reason = str(learned.get("reason") or "sem perfil reconhecido")
        return learned, "Conta salva, mas o OCR não confirmou o aprendizado (" + reason + ")."
    if expected:
        confirmed = set(str(x) for x in learned.get("corrected_fields") or [])
        # O processo OCR real tambem devolve verified_fields: campos que
        # foram relidos CORRETAMENTE apos aprender no proprio PDF.
        # Testes que simulam leitores antigos nao fornecem esta chave.
        verified = learned.get("verified_fields")
        if isinstance(verified, list):
            missed = sorted(field for field in expected if field not in set(verified))
        else:
            # Quando o OCR anterior deixou um campo vazio, a regra pode
            # ser nova sem constar em corrected_fields.
            all_fields = set(str(x) for x in learned.get("fields") or [])
            missed = sorted(field for field in expected if
                            field not in confirmed and
                            (predicted.get(next((col for col, f in LEARNING_FIELDS.items()
                                                if f == field), field)) not in (None, "", 0)
                             or field not in all_fields))
        if missed:
            labels = ", ".join(LEARNING_LABELS.get(field, field) for field in missed)
            return learned, ("Conta salva, mas a correção de " + labels +
                             " ainda não foi aprendida. Confira a leitura do próximo boleto.")
    return learned, ""


def _async_learning_enabled():
    return os.environ.get("CONTAS_ASYNC_LEARNING") == "1"


def _learning_dir():
    return APP_DIR / "ocr_learning_queue"


def _enqueue_layout_learning(account_id, pdf_path, final, predicted):
    """Persist a confirmed example before returning. Never touch financial rows."""
    folder = _learning_dir()
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    job_id = str(int(account_id)) + "-" + secrets.token_hex(8)
    snapshot = folder / (job_id + ".pdf")
    pending = folder / (job_id + ".json")
    tmp = folder / (job_id + ".tmp")
    try:
        shutil.copyfile(pdf_path, snapshot)
        snapshot.chmod(0o600)
        with tmp.open("w", encoding="utf-8") as handle:
            tmp.chmod(0o600)
            json.dump({"account_id": account_id, "final": final,
                       "predicted": predicted}, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, pending)
    except Exception:
        snapshot.unlink(missing_ok=True)
        tmp.unlink(missing_ok=True)
        raise
    LEARNING_WAKE.set()
    return {"queued": True, "job_id": job_id}


def _run_learning_job(pending):
    snapshot = pending.with_suffix(".pdf")
    payload = json.loads(pending.read_text(encoding="utf-8"))
    result, warning = _learn_reviewed_pdf(snapshot, payload["final"], payload["predicted"])
    verified = result.get("verified_fields") or []
    # Keep failed examples for inspection and retry; do not label them learned.
    if warning or not verified:
        print("OCR layout: conta", payload["account_id"], "requer revisão:",
              warning or "nenhum campo verificado", flush=True)
        os.replace(pending, pending.with_suffix(".failed"))
        return
    pending.unlink()
    snapshot.unlink(missing_ok=True)
    print("OCR layout: conta", payload["account_id"], "campos verificados:",
          len(verified), flush=True)


def _learning_worker():
    """One writer per server; durable queue survives restarts and deployments."""
    while True:
        LEARNING_WAKE.clear()
        try:
            for pending in sorted(_learning_dir().glob("*.json"), key=lambda p: p.stat().st_mtime_ns):
                try:
                    _run_learning_job(pending)
                except Exception as exc:
                    print("OCR layout: tarefa preservada para nova tentativa:",
                          type(exc).__name__, flush=True)
                    break
        except OSError as exc:
            print("OCR layout: fila indisponível:", type(exc).__name__, flush=True)
        LEARNING_WAKE.wait(15)


def require_r2_for_pdf_upload():
    """Em HTTPS/VPS não aceitar novos PDFs sem cópia R2 configurada."""
    if (os.environ.get("CONTAS_PUBLIC_ORIGIN", "").startswith("https://")
            and not r2_bridge.enabled()):
        raise RuntimeError(
            "O R2 não está configurado na VPS. Nenhum PDF foi gravado; "
            "restaure a configuração do R2 antes de cadastrar o arquivo."
        )


def create_account_from_preview(data):
    """Confirma campos corrigidos pelo usuário, grava PDF e cadastro atomicamente."""
    started = time.monotonic()
    def elapsed(stage):
        print("CONTAS IMPORTACAO:", stage, round(time.monotonic()-started, 3), "s", flush=True)
    ticket = str(data.get("ticket") or "")
    source, source_name, predicted = pdf_workflows.take_preview(ticket)
    fields = normalize(data)
    require_r2_for_pdf_upload()
    # Se o usuario apagou Observacoes, conservar o nome de origem do PDF
    # como identificacao do cadastro. Nunca usar um nome vazio/aleatorio.
    if not fields["observacoes"]:
        fields["observacoes"] = _nome_pdf_organizado(source_name, "BOLETO")
    # Arquivo original + banco são confirmados como uma unidade.
    with LOCK:
        elapsed('lock adquirido')
        temp = None
        target = None
        created = False
        remote_written = False
        account_id = None
        try:
            with connection(write=True) as conn:
                pdf_workflows.check_duplicate(
                    conn, source, fields,
                    remote_metadata=r2_bridge.metadata if r2_bridge.enabled() else None,
                    remote_read=r2_bridge.read_pdf if r2_bridge.enabled() else None,
                )
                elapsed('duplicidades verificadas')
                target, organized = _pdf_destination(fields, source_name, None)
                temp = target.with_name("." + target.stem + "_" + secrets.token_hex(6) + ".part")
                shutil.copyfile(source, temp)
                if target.exists():
                    raise RuntimeError("Arquivo existente no destino: a importação foi cancelada.")
                os.replace(temp, target)
                created = True
                columns = ",".join(FIELDS)
                marks = ",".join("?" for _ in FIELDS)
                result = conn.execute(
                    f"INSERT INTO contas ({columns},criado_em,atualizado_em,pdf_conta) "
                    f"VALUES ({marks},?,?,?)",
                    [fields[key] for key in FIELDS] + [stamp(), stamp(), str(target)],
                )
                account_id = int(result.lastrowid)
                holerites.assign(conn, account_id, data)
                # Gravar no R2 antes de confirmar o lançamento no SQLite.
                # Se o R2 não aceitar o PDF, o banco e o arquivo local são
                # revertidos: nunca informar sucesso sem a cópia na nuvem.
                if r2_bridge.enabled():
                    r2_bridge.write_pdf(account_id, source.read_bytes())
                    remote_written = True
                elapsed('PDF e R2 gravados')
        except Exception:
            if remote_written and account_id is not None:
                try:
                    r2_bridge.delete_pdf(account_id)
                except Exception:
                    # Nunca perder o PDF local só porque o rollback remoto
                    # falhou: o objeto órfão não deve ser confundido com
                    # uma conta confirmada. Erro permanece no log.
                    pass
            if temp is not None:
                temp.unlink(missing_ok=True)
            if created and target is not None:
                target.unlink(missing_ok=True)
            raise
    elapsed('banco confirmado')
    pdf_workflows.consume_preview(ticket)
    # A mesma aprendizagem V2 do desktop, após os dados serem confirmados.
    # Um problema de aprendizado NUNCA perde ou duplica o boleto recém-gravado.
    if _async_learning_enabled():
        try:
            learning = _enqueue_layout_learning(account_id, target, fields, predicted)
            warning = ""
        except Exception as exc:
            learning = {}
            warning = "Conta salva, mas não foi possível guardar o exemplo de aprendizado. " + str(exc)
    else:
        learning, warning = _learn_reviewed_pdf(target, fields, predicted)
    elapsed("resposta pronta")
    return {"id": account_id, "name": target.name,
            "folder": str(target.parent), "organized": organized,
            "learning": learning, "warning": warning}


def edit_account(account_id, data):
    values = normalize(data)
    with LOCK, connection(write=True) as conn:
        original = dict(account(conn, account_id))
        pdf_workflows.check_duplicate_fields(conn, values, exclude_id=account_id)
        # Não toca em pagamentos, PDFs, atividade cloud ou datas de envio.
        pairs = ",".join(f"{key}=?" for key in FIELDS)
        conn.execute(
            f"UPDATE contas SET {pairs},atualizado_em=? WHERE id=?",
            [values[c] for c in FIELDS] + [stamp(), account_id])
        holerites.assign(conn, account_id, data)
    # Edicao manual de um campo previamente lido errado TAMBEM ensina o
    # layout do PDF. Antes, so o cadastro novo treinava o leitor.
    changed = _learning_differences(values, original)
    previous_pdf = str(original.get("pdf_conta") or "").strip()
    if not changed or not previous_pdf or not Path(previous_pdf).is_file():
        return {"learning": {}, "warning": ""}
    learned, warning = _learn_reviewed_pdf(
        Path(previous_pdf), values, original, required=changed
    )
    return {"learning": learned, "warning": warning}


def remove_account(account_id):
    with connection(write=True) as conn:
        account(conn, account_id)
        paid = conn.execute(
            "SELECT 1 FROM pagamentos WHERE conta_id=? LIMIT 1", (account_id,)
        ).fetchone()
        if paid:
            raise ValueError("Conta com pagamento registrado não pode ser excluída aqui.")
        # Não apagar PDF físico nem comprovantes ou arquivos sincronizados.
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                        "AND name='cc_account_tags'").fetchone():
            conn.execute("DELETE FROM cc_account_tags WHERE account_id=?", (account_id,))
        if holerites.tables_exist(conn):
            conn.execute("DELETE FROM holerite_lancamentos WHERE conta_id=?", (account_id,))
        if send_history_exists(conn):
            conn.execute("DELETE FROM account_send_history WHERE account_id=?", (account_id,))
        conn.execute("DELETE FROM contas WHERE id=?", (account_id,))


def payment_text(data):
    """Mensagem enxuta para envio. Não modifica cadastro, PDF ou pagamentos."""
    values = normalize(data)
    money = f"{values['valor']:,.2f}".replace(",", "@").replace(".", ",").replace("@", ".")
    # Remover somente a extensao .pdf no fim da observacao exibida.
    # O nome armazenado no cadastro e no arquivo permanece intacto.
    observation = re.sub(r"(?i)\.pdf\s*$", "", values["observacoes"]).strip()
    parts = [
        "RECEBEDOR: " + values["fornecedor"],
        "VALOR: R$ " + money,
    ]
    if observation:
        parts.append(observation)
    if values["codigo_pagamento"]:
        parts.append(values["codigo_pagamento"])
    return "\n\n".join(parts)


def prepare_send(account_id):
    with connection() as conn:
        data = account(conn, account_id)
        payroll = holerites.linked_one(conn, account_id)
    if payroll:
        # A chave padrao acompanha o funcionario sem ficar gravada nos
        # lancamentos antigos. Codigo digitado nesta conta tem prioridade.
        if not str(data.get("codigo_pagamento") or "").strip():
            data["codigo_pagamento"] = payroll["pix_padrao"]
        data["fornecedor"] = payroll["funcionario_nome"]
    text = payment_text(data)
    nonce = secrets.token_urlsafe(24)
    with LOCK:
        now = time.monotonic()
        for key, (_aid, expires) in list(PENDING.items()):
            if expires < now:
                del PENDING[key]
        PENDING[nonce] = (account_id, now + 120)
    return {"text": text, "nonce": nonce}


def confirm_send(account_id, nonce):
    with LOCK:
        record = PENDING.pop(str(nonce), None)
    if record is None or record[0] != account_id or record[1] < time.monotonic():
        raise ValueError("Cópia não confirmada. Repita a ação.")
    with LOCK, connection(write=True) as conn:
        conn.execute("BEGIN IMMEDIATE")
        now=stamp()
        record_send(conn,account_id,now,"individual")
        saved = conn.execute(
            "UPDATE contas SET enviado_pagamento_em="
            "COALESCE(NULLIF(TRIM(enviado_pagamento_em),''),?),"
            "atualizado_em=? WHERE id=?",
            (now, now, account_id)
        )
        if saved.rowcount != 1:
            raise RuntimeError("Envio não foi registrado.")
    with connection() as conn:
        row = account(conn, account_id)
        if not str(row.get("enviado_pagamento_em") or "").strip():
            raise RuntimeError("Registro de envio não confirmado.")
    return row["enviado_pagamento_em"]


def _batch_ids(data):
    raw = data.get("ids") or []
    if not isinstance(raw, list) or len(raw) > 200 or not raw:
        raise ValueError("Selecione de 1 a 200 contas.")
    try:
        ids = sorted({int(value) for value in raw})
    except (ValueError, TypeError) as exc:
        raise ValueError("Identificadores de contas inválidos.") from exc
    if not ids or ids[0] <= 0:
        raise ValueError("Conta inválida.")
    return ids


def prepare_batch_send(data):
    ids = _batch_ids(data)
    with connection() as conn:
        details = []
        for account_id in ids:
            info = account(conn, account_id)
            details.append(payment_text(info))
    nonce = secrets.token_urlsafe(24)
    with LOCK:
        for key, (_ids, expiration) in list(PENDING_BATCH.items()):
            if expiration < time.monotonic():
                PENDING_BATCH.pop(key, None)
        PENDING_BATCH[nonce] = (ids, time.monotonic() + 120)
    return {"nonce": nonce, "count": len(ids),
            "text": "\n\n" + ("-" * 40) + "\n\n".join(
                ["CONTA " + str(ids[i]) + "\n" + message for i, message in enumerate(details)]
            )}


def confirm_batch_send(data):
    nonce = str(data.get("nonce") or "")
    with LOCK:
        record = PENDING_BATCH.pop(nonce, None)
        if not record or record[1] < time.monotonic():
            raise ValueError("Cópia em lote não foi confirmada. Repita.")
        ids = record[0]
        with connection(write=True) as conn:
            conn.execute("BEGIN IMMEDIATE")
            now = stamp()
            for account_id in ids:
                record_send(conn,account_id,now,"batch")
                conn.execute(
                    "UPDATE contas SET enviado_pagamento_em="
                    "COALESCE(NULLIF(TRIM(enviado_pagamento_em),''),?),"
                    "atualizado_em=? WHERE id=?",
                    (now, now, account_id),
                )
        return {"count": len(ids), "sent": True}


def create_staff_manual_credit(data):
    """Create an ordinary payable, not a fake payroll; safe to retry."""
    from decimal import Decimal, InvalidOperation
    operation=str(data.get("operation") or "")
    if not re.fullmatch(r"[a-f0-9]{32}",operation):
        raise ValueError("Operação inválida.")
    eid=int(data.get("employee_id") or 0)
    try:
        gross=Decimal(str(data.get("amount")))
        if not gross.is_finite() or gross<=0 or gross>1000000000 or gross!=gross.quantize(Decimal("0.01")):
            raise ValueError("Informe um valor positivo com até dois decimais.")
    except InvalidOperation:
        raise ValueError("Valor inválido.") from None
    due=str(data.get("due") or "")
    date.fromisoformat(due)
    with LOCK, connection(write=True) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""CREATE TABLE IF NOT EXISTS staff_manual_accounts(
            account_id INTEGER PRIMARY KEY, employee_id INTEGER NOT NULL,
            operation TEXT NOT NULL UNIQUE, original_amount TEXT NOT NULL,
            due TEXT NOT NULL)""")
        found=conn.execute("SELECT * FROM staff_manual_accounts WHERE operation=?",(operation,)).fetchone()
        if found:
            if int(found["employee_id"])!=eid or Decimal(found["original_amount"])!=gross or found["due"]!=due:
                raise ValueError("Operação incompatível.")
            account(conn,int(found["account_id"]))
            return {"id":int(found["account_id"])}
        employee=next((p for p in holerites.get_employees(conn) if int(p["id"])==eid),None)
        if not employee or not str(employee.get("chave_pix") or "").strip():
            raise ValueError("Cadastre o Pix do funcionário antes de gerar.")
        if employee["total_holerites"]:
            raise ValueError("Funcionário com holerite cadastrado não permite crédito avulso.")
        if conn.execute("""SELECT 1 FROM staff_manual_accounts m JOIN contas c ON c.id=m.account_id
            WHERE m.employee_id=? AND NOT EXISTS (SELECT 1 FROM pagamentos p WHERE p.conta_id=c.id
            AND TRIM(COALESCE(p.data_pagamento,''))<>'')""",(eid,)).fetchone():
            raise ValueError("Já existe pagamento avulso em aberto. Atualize e utilize esse lançamento.")
        month_names=("janeiro","fevereiro","março","abril","maio","junho","julho","agosto","setembro","outubro","novembro","dezembro")
        payment_date=date.fromisoformat(due)
        payment_label=f"Pagamento mês de {month_names[payment_date.month-1]}/{payment_date.year}"
        values=normalize({"fornecedor":employee["nome"],"valor":str(gross),
            "vencimento":due,"referencia":payment_label,"observacoes":payment_label,
            "codigo_pagamento":employee["chave_pix"],"tipo_pagamento":"Pix"})
        columns=",".join(FIELDS)
        placeholders=",".join("?" for _ in FIELDS)
        record=conn.execute(f"INSERT INTO contas ({columns},criado_em,atualizado_em) VALUES ({placeholders},?,?)",
                            [values[c] for c in FIELDS]+[stamp(),stamp()])
        aid=int(record.lastrowid)
        conn.execute("INSERT INTO staff_manual_accounts VALUES(?,?,?,?,?)",(aid,eid,operation,str(gross),due))
        return {"id":aid}


def staff_payment_send(data):
    """Atomic, idempotent application of confirmed staff payment amounts."""
    from decimal import Decimal, InvalidOperation
    operation = str(data.get("operation") or "")
    if not re.fullmatch(r"[a-f0-9]{32}", operation):
        raise ValueError("Identificador de pagamento inválido.")
    rows = data.get("accounts")
    if not isinstance(rows, list) or not 1 <= len(rows) <= 200:
        raise ValueError("Selecione as contas do pagamento.")
    def cents(raw):
        try:
            value = Decimal(str(raw))
            if not value.is_finite() or value <= 0 or value != value.quantize(Decimal("0.01")):
                raise ValueError()
            return value
        except (ValueError, InvalidOperation):
            raise ValueError("Valor do pagamento inválido.") from None
    prepared = []
    for row in rows:
        aid = int(row["id"])
        before, after = cents(row["before"]), cents(row["after"])
        if aid <= 0 or after > before:
            raise ValueError("Desconto inválido.")
        already_sent = row.get("already_sent", False)
        if type(already_sent) is not bool:
            raise ValueError("Estado de envio inválido.")
        prepared.append((aid, before, after, already_sent))
    if len({r[0] for r in prepared}) != len(prepared):
        raise ValueError("Conta repetida na seleção.")
    # Preserve signatures of existing operations that used the old contract.
    signature = json.dumps([[a,str(b),str(c),True] if sent else [a,str(b),str(c)]
                            for a,b,c,sent in prepared], separators=(",",":"))
    with LOCK, connection(write=True) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""CREATE TABLE IF NOT EXISTS staff_payment_operations(
            operation TEXT PRIMARY KEY, signature TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        existing = conn.execute("SELECT signature FROM staff_payment_operations WHERE operation=?", (operation,)).fetchone()
        if existing:
            if existing[0] != signature:
                raise ValueError("Operação já utilizada com outros valores.")
            return {"sent": True, "operation": operation, "count": len(prepared)}
        for aid,before,after,already_sent in prepared:
            row = account(conn, aid)
            current_sent = bool(str(row.get("enviado_pagamento_em") or "").strip())
            if cents(row["valor"]) != before or current_sent != already_sent:
                raise ValueError("Valor ou estado de envio alterado. Atualize antes de gerar.")
            if conn.execute("SELECT 1 FROM pagamentos WHERE conta_id=? AND TRIM(COALESCE(data_pagamento,''))<>''", (aid,)).fetchone():
                raise ValueError("Conta já paga. Atualize antes de gerar.")
        now=stamp()
        for aid,before,after,already_sent in prepared:
            record_send(conn,aid,now,"staff")
            conn.execute("UPDATE contas SET valor=?,enviado_pagamento_em=COALESCE(NULLIF(TRIM(enviado_pagamento_em),\'\'),?),atualizado_em=? WHERE id=?",
                         (float(after),now,now,aid))
        conn.execute("INSERT INTO staff_payment_operations(operation,signature) VALUES(?,?)", (operation,signature))
    return {"sent": True, "operation": operation, "count": len(prepared)}


def restore_legacy_staff_discount(data):
    """Restore a previously reduced unpaid payroll, never train OCR or pay."""
    from decimal import Decimal
    operation = str(data.get("operation") or "")
    if not re.fullmatch(r"[a-f0-9]{32}", operation):
        raise ValueError("Operação inválida.")
    aid = int(data["id"])
    eid = int(data["employee_id"])
    before = Decimal(str(data["before"]))
    after = Decimal(str(data["after"]))
    sent = data.get("sent")
    if (type(sent) is not bool or not before.is_finite() or not after.is_finite()
            or before <= 0 or after <= before or after > 1000000000
            or before != before.quantize(Decimal("0.01"))
            or after != after.quantize(Decimal("0.01"))):
        raise ValueError("Valores da restauração inválidos.")
    signature = json.dumps(["legacy-release",aid,eid,str(before),str(after),sent])
    with LOCK, connection(write=True) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""CREATE TABLE IF NOT EXISTS staff_payment_operations(
            operation TEXT PRIMARY KEY, signature TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        previous = conn.execute("SELECT signature FROM staff_payment_operations WHERE operation=?",(operation,)).fetchone()
        if previous:
            if previous[0] != signature:
                raise ValueError("Operação incompatível.")
            return {"restored":True,"id":aid}
        info = account(conn, aid)
        payroll = holerites.linked_one(conn, aid)
        if not payroll or int(payroll["funcionario_id"]) != eid:
            raise ValueError("Funcionário do holerite mudou.")
        if Decimal(str(info["valor"])) != before or bool(str(info.get("enviado_pagamento_em") or "").strip()) != sent:
            raise ValueError("Valor ou situação do envio mudou. Confira antes de restaurar.")
        if conn.execute("SELECT 1 FROM pagamentos WHERE conta_id=? AND TRIM(COALESCE(data_pagamento,''))<>''",(aid,)).fetchone():
            raise ValueError("Holerite já pago. Não será restaurado.")
        # Preserve the previous send for audit before invalidating it.
        preserve_legacy_send(conn,aid,info.get("enviado_pagamento_em"))
        # Invalidate a prior unpaid send only with explicit approval from Central.
        conn.execute("UPDATE contas SET valor=?,enviado_pagamento_em=NULL,atualizado_em=? WHERE id=?",(float(after),stamp(),aid))
        conn.execute("INSERT INTO staff_payment_operations(operation,signature) VALUES(?,?)",(operation,signature))
    return {"restored":True,"id":aid}


def batch_pay(data):
    ids = _batch_ids(data)
    date_paid = str(data.get("data_pagamento") or "")
    try:
        date.fromisoformat(date_paid)
    except ValueError as exc:
        raise ValueError("Data de pagamento inválida.") from exc
    paid, errors = [], {}
    for account_id in ids:
        try:
            register_payment(account_id, {"data_pagamento": date_paid})
            paid.append(account_id)
        except (ValueError, OSError, RuntimeError, sqlite3.Error) as exc:
            errors[str(account_id)] = str(exc)
    return {"paid": paid, "errors": errors, "count": len(paid)}


def batch_suggest(data):
    ids = _batch_ids(data)
    sys.path.insert(0, str(ROOT / "source_current"))
    from controle_contas.cloud_sync import suggest_payments
    result = suggest_payments(ids)
    if result.get("ok") is False or int(result.get("quantidade", -1)) != len(ids):
        raise RuntimeError("A nuvem não confirmou todas as contas selecionadas.")
    return {"count": len(ids), "suggested": True}


def register_payment(account_id, data):
    paid_on = str(data.get("data_pagamento") or "").strip()
    try:
        date.fromisoformat(paid_on)
    except ValueError as exc:
        raise ValueError("Data do pagamento inválida.") from exc
    with LOCK, connection(write=True) as conn:
        conn.execute("BEGIN IMMEDIATE")
        info = account(conn, account_id)
        already = conn.execute(
            "SELECT 1 FROM pagamentos WHERE conta_id=? AND "
            "data_pagamento IS NOT NULL AND TRIM(data_pagamento)<>'' LIMIT 1",
            (account_id,)
        ).fetchone()
        if already:
            raise ValueError("Esta conta já possui um pagamento registrado.")
        table = {r["name"]: r for r in conn.execute("PRAGMA table_info(pagamentos)")}
        values = {
            "conta_id": account_id,
            "valor_pago": float(info["valor"]),
            "data_pagamento": paid_on,
            "beneficiario": str(info.get("fornecedor") or ""),
            "documento_beneficiario": str(info.get("documento") or ""),
            "pdf_comprovante": "",
            "resultado_conferencia": "Sem comprovante",
            "detalhes_conferencia": "Pagamento manual no app portátil; comprovante pendente.",
            "criado_em": stamp(),
            "atualizado_em": stamp(),
        }
        # Evita inventar o schema da versão compilada: usa somente colunas reais.
        unknown_required = [
            row["name"] for row in table.values()
            if row["notnull"] and row["dflt_value"] is None
            and not row["pk"] and row["name"] not in values
        ]
        if unknown_required:
            raise RuntimeError("Estrutura de pagamento não compatível: "
                               + ", ".join(unknown_required))
        cols = [name for name in values if name in table]
        for must in ("conta_id", "data_pagamento", "valor_pago"):
            if must not in cols:
                raise RuntimeError("Estrutura de pagamento incompleta.")
        conn.execute(
            "INSERT INTO pagamentos (" + ",".join(cols) + ") VALUES ("
            + ",".join("?" for _ in cols) + ")",
            [values[name] for name in cols],
        )
    with connection() as conn:
        found = conn.execute(
            "SELECT data_pagamento FROM pagamentos WHERE conta_id=? "
            "ORDER BY id DESC LIMIT 1", (account_id,)
        ).fetchone()
        if found is None or found["data_pagamento"] != paid_on:
            raise RuntimeError("Pagamento não foi confirmado.")


def check_receipt_for_account(account_id: int, data: bytes) -> dict:
    """Conferir sem gravar e antes de alterar qualquer PDF."""
    pdf_workflows.check_pdf(data)
    with connection() as conn:
        selected = dict(account(conn, account_id))
        rows = [dict(row) for row in conn.execute(
            "SELECT id,fornecedor,valor,vencimento,codigo_pagamento,pdf_conta FROM contas"
        )]
        payment_columns = {row["name"] for row in conn.execute(
            "PRAGMA table_info(pagamentos)"
        )}
        # Compatibilidade com bancos instalados antigos: a coluna de
        # historico de conferencia pode nao existir nessa versao.
        prior = ([str(row[0] or "") for row in conn.execute(
            "SELECT detalhes_conferencia FROM pagamentos WHERE detalhes_conferencia IS NOT NULL"
        )] if "detalhes_conferencia" in payment_columns else [])
    return receipt_matching.verify_receipt(data, selected, rows, prior)


def identify_receipt(data: bytes) -> dict:
    """Localiza candidatas na base inteira; leitura sem gravacao nem mesclagem."""
    pdf_workflows.check_pdf(data)
    with connection() as conn:
        records = [dict(row) for row in conn.execute(
            "SELECT c.id,c.fornecedor,c.valor,c.vencimento,c.codigo_pagamento,"
            "c.pdf_conta, EXISTS(SELECT 1 FROM pagamentos p "
            "WHERE p.conta_id=c.id AND p.data_pagamento IS NOT NULL "
            "AND TRIM(p.data_pagamento)<>'') AS is_paid "
            "FROM contas c"
        )]
        columns = {row["name"] for row in conn.execute(
            "PRAGMA table_info(pagamentos)"
        )}
        prior = ([str(row[0] or "") for row in conn.execute(
            "SELECT detalhes_conferencia FROM pagamentos "
            "WHERE detalhes_conferencia IS NOT NULL"
        )] if "detalhes_conferencia" in columns else [])
    return receipt_matching.discover_receipt(data, records, prior)


def eligible_receipt_accounts(data: bytes) -> dict:
    """Consulta somente leitura; nunca anexa PDF nem registra pagamento."""
    pdf_workflows.check_pdf(data)
    with connection() as conn:
        rows = [dict(row) for row in conn.execute(
            "SELECT c.id,c.fornecedor,c.documento,c.valor,c.vencimento,c.codigo_pagamento,c.pdf_conta,"
            "EXISTS(SELECT 1 FROM pagamentos p WHERE p.conta_id=c.id "
            "AND p.data_pagamento IS NOT NULL AND TRIM(p.data_pagamento)<>'') "
            "AS is_paid FROM contas c"
        )]
        payroll=holerites.linked_accounts(conn)
        employees=holerites.get_employees(conn)
        by_employee={int(e['id']):e for e in employees}
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='staff_manual_accounts'").fetchone():
            for m in conn.execute('SELECT account_id,employee_id FROM staff_manual_accounts'):
                e=by_employee.get(int(m['employee_id']))
                if e:
                    payroll.setdefault(int(m['account_id']),{'funcionario_id':e['id'],'funcionario_nome':e['nome'],'pix_padrao':e['chave_pix']})
        for row in rows:
            link=payroll.get(int(row["id"]))
            if link:
                row["funcionario_id"]=link.get("funcionario_id")
                row["pix_padrao"]=link.get("pix_padrao")
                row["funcionario_nome"]=link.get("funcionario_nome")
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(pagamentos)")}
        prior = ([str(r[0] or "") for r in conn.execute(
            "SELECT detalhes_conferencia FROM pagamentos "
            "WHERE detalhes_conferencia IS NOT NULL"
        )] if "detalhes_conferencia" in columns else [])
    return receipt_matching.eligible_receipt_accounts(data, rows, prior, employees)


def register_payment_with_receipt(account_id: int, paid_on: str, data: bytes, *, manual_confirmed: bool = False, auto_verified: bool = False, eligible_confirmed: bool = False, image_origin: bool = False):
    """Mescla comprovante ao PDF original, valida páginas e só então registra.

    O banco e os arquivos originais são restaurados se alguma etapa falhar.
    A cópia de segurança antes da primeira escrita já existe em connection().
    """
    pdf_workflows.check_pdf(data)
    require_r2_for_pdf_upload()
    try:
        date.fromisoformat(str(paid_on))
    except ValueError as exc:
        raise ValueError("Data do pagamento inválida.") from exc
    with LOCK:
        with connection() as conn:
            info = account(conn, account_id)
            previously = conn.execute(
                "SELECT 1 FROM pagamentos WHERE conta_id=? AND "
                "data_pagamento IS NOT NULL AND TRIM(data_pagamento)<>'' LIMIT 1",
                (account_id,),
            ).fetchone()
            if previously:
                raise ValueError("Esta conta já está paga. Nenhum PDF foi alterado.")
        if auto_verified and eligible_confirmed:
            raise ValueError("Modos de pagamento incompatíveis.")
        if eligible_confirmed:
            # Mesmo após o clique, recalcule os elegíveis no banco atual.
            # Identificação por ID de cobrança NÃO é exigida neste fluxo.
            eligible = eligible_receipt_accounts(data)
            if (eligible["status"] != "eligible" or
                    account_id not in eligible["candidate_ids"]):
                raise ValueError("Esta conta não é elegível para o comprovante. "
                                 "Nenhum PDF foi alterado.")
            actual_paid = eligible.get("payment_date")
            if actual_paid and actual_paid != str(paid_on):
                raise ValueError("A data informada difere da data no comprovante.")
        if auto_verified:
            match = identify_receipt(data)
            if (match["status"] != "verified"
                    or match["matched_account_id"] != account_id):
                raise ValueError(
                    "Não existe correspondência única comprovada para esta conta. "
                    "Nenhum PDF foi alterado."
                )
            if match.get("payment_date") != str(paid_on):
                raise ValueError("A data de pagamento não coincide com o comprovante.")
            if match.get("receipt_value") is None:
                raise ValueError("Valor pago não encontrado no comprovante.")
        verification = check_receipt_for_account(account_id, data)
        if image_origin:
            # Fotos de comprovante não têm texto selecionável para cruzar
            # com a cobrança. Bloqueie até a associação visual ser aprovada.
            verification["manual_required"] = True
            if not manual_confirmed:
                raise ValueError(
                    "Comprovante em imagem: confira o documento e marque "
                    "a confirmação manual antes de registrar."
                )
        # Para a seleção explícita de elegíveis, o identificador antigo pode
        # não estar no comprovante. A duplicidade já é bloqueada acima.
        if verification["status"] == "conflict" and not eligible_confirmed:
            raise ValueError(verification["reason"] + " Nenhum PDF foi alterado.")
        if auto_verified and verification["status"] != "verified":
            raise ValueError("Identificador não confirmado no boleto. Nenhum PDF foi alterado.")
        if verification["manual_required"] and not manual_confirmed and not auto_verified and not eligible_confirmed:
            raise ValueError(verification["reason"] + " Confirme a associação antes de continuar.")
        raw = str(info.get("pdf_conta") or "").strip()
        existing = Path(raw) if raw else None
        if existing and not existing.is_file():
            existing = None
        if existing is None:
            target, _ = _pdf_destination(info, "COMPROVANTE.pdf", account_id)
        else:
            target = existing
        temporary = target.with_name("." + target.stem + "_" + secrets.token_hex(6) + ".part.pdf")
        backup = target.with_name("." + target.stem + "_" + secrets.token_hex(6) + ".restore.pdf") if existing else None
        replaced = False
        remote_written = False
        remote_before = (r2_bridge.read_pdf(account_id)
                         if r2_bridge.enabled() and r2_bridge.available(account_id)
                         else None)
        try:
            if existing is None and remote_before is not None:
                with r2_bridge.temp_pdf(remote_before) as original:
                    pages = pdf_workflows.merge_receipt(Path(original), data, temporary)
            else:
                pages = pdf_workflows.merge_receipt(existing, data, temporary)
            if backup:
                shutil.copy2(target, backup)
            os.replace(temporary, target)
            replaced = True
            # O PDF FINAL (boleto + comprovante) deve substituir a versão R2
            # antes de confirmar o pagamento. A cópia Windows será feita
            # automaticamente pelo navegador lendo este mesmo PDF da VPS.
            if r2_bridge.enabled():
                r2_bridge.write_pdf(account_id, target.read_bytes(), pages)
                remote_written = True
            # A função de registro preserva os campos originais e a conferência
            # automática fica desativada, como no último desktop.
            with connection(write=True) as conn:
                account(conn, account_id)
                if conn.execute(
                    "SELECT 1 FROM pagamentos WHERE conta_id=? AND "
                    "data_pagamento IS NOT NULL AND TRIM(data_pagamento)<>'' LIMIT 1",
                    (account_id,),
                ).fetchone():
                    raise ValueError("Pagamento já registrado. Restaurei o PDF original.")
                table = {r["name"]: r for r in conn.execute("PRAGMA table_info(pagamentos)")}
                values = {
                    "conta_id": account_id,
                    "valor_pago": float(info["valor"]),
                    "data_pagamento": str(paid_on),
                    "beneficiario": str(info.get("fornecedor") or ""),
                    "documento_beneficiario": str(info.get("documento") or ""),
                    "pdf_comprovante": str(target),
                    "resultado_conferencia": (
                        "Confirmado pelo usuário" if eligible_confirmed else
                        "Identificador confirmado" if verification["status"] == "verified" else
                        "Confirmado pelo usuário" if verification["manual_required"] or manual_confirmed else "Não conferido"
                    ),
                    "detalhes_conferencia": (
                        ("Imagem do comprovante convertida em PDF. " if image_origin else "") +
                        ("Selecionado entre contas elegíveis e confirmado pelo usuário. "
                         if eligible_confirmed else verification["reason"] + " ") +
                        "SHA256:" + verification["sha256"] +
                        (" E2E:" + verification["e2e"] if verification["e2e"] else "") +
                        (" DARFCTRL:" + eligible["payment_control"]
                         if eligible_confirmed and eligible.get("payment_control") else "") +
                        " Comprovante mesclado e páginas confirmadas."
                    ),
                    "criado_em": stamp(),
                    "atualizado_em": stamp(),
                }
                missing = [
                    row["name"] for row in table.values()
                    if row["notnull"] and row["dflt_value"] is None
                    and not row["pk"] and row["name"] not in values
                ]
                if missing:
                    raise RuntimeError("Colunas necessárias desconhecidas: " + ", ".join(missing))
                cols = [name for name in values if name in table]
                conn.execute(
                    "INSERT INTO pagamentos (" + ",".join(cols) + ") VALUES ("
                    + ",".join("?" for _ in cols) + ")",
                    [values[name] for name in cols],
                )
                if existing is None:
                    conn.execute(
                        "UPDATE contas SET pdf_conta=?,atualizado_em=? WHERE id=?",
                        (str(target), stamp(), account_id),
                    )
            return {"paid": True, "merged": True, "pages": pages, "pdf": str(target)}
        except Exception:
            if remote_written:
                try:
                    if remote_before is None:
                        r2_bridge.delete_pdf(account_id)
                    else:
                        r2_bridge.write_pdf(account_id, remote_before)
                except Exception:
                    pass
            if replaced:
                if backup and backup.is_file():
                    try:
                        os.replace(backup, target)
                    except OSError as restore_error:
                        # NUNCA apagar o unico backup se o arquivo original
                        # estiver bloqueado pelo Windows ou outro programa.
                        saved_backup = str(backup)
                        backup = None  # finally nao pode apagar este arquivo!
                        raise RuntimeError(
                            "Falha ao restaurar o PDF após erro no pagamento. "
                            "O backup original foi PRESERVADO em: " + saved_backup
                        ) from restore_error
                elif existing is None:
                    target.unlink(missing_ok=True)
            raise
        finally:
            temporary.unlink(missing_ok=True)
            # backup vira None quando uma restauração falha: nesse caso
            # preservar o arquivo para recuperação manual.
            if backup:
                backup.unlink(missing_ok=True)


def register_compound_receipt(ids, paid_on, data):
    """One confirmed transfer allocated across multiple payables, one DB commit."""
    if __package__:
        from . import compound_pdf
    else:
        import compound_pdf
    pdf_workflows.check_pdf(data)
    require_r2_for_pdf_upload()
    if not isinstance(ids,list) or not 2<=len(ids)<=20 or any(type(i) is not int or i<=0 for i in ids) or len(set(ids))!=len(ids):
        raise ValueError("Selecione de 2 a 20 contas distintas.")
    date.fromisoformat(paid_on)
    with LOCK:
        report=eligible_receipt_accounts(data)
        if report["status"]!="compound" or not set(ids).issubset(set(report["candidate_ids"])):
            raise ValueError("Pagamento composto não elegível. Confira novamente; nenhuma baixa realizada.")
        if sum(report["candidate_amounts"][str(i)] for i in ids)!=report["target_cents"]:
            raise ValueError("A soma das contas deve coincidir exatamente com o comprovante.")
        if report.get("payment_date") and report["payment_date"]!=paid_on:
            raise ValueError("A data informada difere do comprovante.")
        digest=hashlib.sha256(data).hexdigest()
        e2es=sorted(receipt_matching._labels(receipt_matching.receipt_text(data))["e2e"])
        marker="SHA256:"+digest+(" E2E:"+e2es[0] if e2es else "")
        group=secrets.token_hex(12)
        records=[]
        remote=r2_bridge.enabled()
        try:
            with connection(write=True) as conn:
                conn.execute("BEGIN IMMEDIATE")
                table={r["name"]:r for r in conn.execute("PRAGMA table_info(pagamentos)")}
                if "detalhes_conferencia" not in table:
                    raise ValueError("Banco sem histórico de conferência; atualização necessária.")
                if any(("SHA256:"+digest in str(r[0] or "") or any("E2E:"+e in str(r[0] or "") for e in e2es))
                       for r in conn.execute("SELECT detalhes_conferencia FROM pagamentos")):
                    raise ValueError("Comprovante já utilizado.")
                paths=set()
                for aid in ids:
                    info=account(conn,aid)
                    if receipt_matching.money_cents(info["valor"])!=report["candidate_amounts"][str(aid)] or conn.execute(
                        "SELECT 1 FROM pagamentos WHERE conta_id=? AND TRIM(COALESCE(data_pagamento,''))<>''",(aid,)).fetchone():
                        raise ValueError("Conta alterada ou já paga. Atualize a conferência.")
                    raw=str(info.get("pdf_conta") or "").strip()
                    existing=Path(raw) if raw else None
                    if existing and not existing.is_file():
                        raise FileNotFoundError("PDF original indisponível. Nenhuma baixa realizada.")
                    target=existing or _pdf_destination(info,"COMPROVANTE.pdf",aid)[0]
                    if target.resolve() in paths:
                        raise ValueError("Contas compartilham o mesmo caminho de PDF. Confira os documentos.")
                    paths.add(target.resolve())
                    temporary=target.with_name("."+target.stem+"_"+group+".part.pdf")
                    backup=target.with_name("."+target.stem+"_"+group+".restore.pdf") if existing else None
                    rec={"id":aid,"info":info,"target":target,"temp":temporary,"backup":backup,"existing":existing,
                         "replaced":False,"remote_attempt":False,"remote_before":None}
                    records.append(rec)
                    if backup:
                        shutil.copy2(target,backup)
                    if remote and r2_bridge.metadata(aid,fresh=True) is not None:
                        rec["remote_before"]=r2_bridge.read_pdf(aid)
                    if rec["remote_before"] is not None:
                        if existing is None or existing.read_bytes()!=rec["remote_before"]:
                            raise ValueError("PDF local e R2 divergentes; restaure o original antes de pagar.")
                # Create one PDF and copy its exact bytes to each distinct account path.
                pages=compound_pdf.merge_compound([rec["existing"] for rec in records],data,records[0]["temp"])
                for rec in records[1:]:
                    rec["temp"].parent.mkdir(parents=True,exist_ok=True)
                    shutil.copyfile(records[0]["temp"],rec["temp"])
                for rec in records:
                    rec["pages"]=pages
                # All originals prepared before any replacement. No partial DB payments.
                for rec in records:
                    aid=rec["id"]; info=rec["info"]; target=rec["target"]
                    os.replace(rec["temp"],target);rec["replaced"]=True
                    if remote:
                        rec["remote_attempt"]=True
                        r2_bridge.write_pdf(aid,target.read_bytes(),rec["pages"])
                    values={"conta_id":aid,"valor_pago":float(info["valor"]),"data_pagamento":paid_on,
                            "beneficiario":str(info.get("fornecedor") or ""),"documento_beneficiario":str(info.get("documento") or ""),
                            "pdf_comprovante":str(target),"resultado_conferencia":"Confirmado pelo usuário",
                            "detalhes_conferencia":"Pagamento composto confirmado. GRUPO:"+group+" "+marker+" "+compound_pdf.MARK,
                            "criado_em":stamp(),"atualizado_em":stamp()}
                    missing=[r["name"] for r in table.values() if r["notnull"] and r["dflt_value"] is None and not r["pk"] and r["name"] not in values]
                    if missing:
                        raise RuntimeError("Colunas necessárias desconhecidas: "+", ".join(missing))
                    cols=[k for k in values if k in table]
                    conn.execute("INSERT INTO pagamentos ("+",".join(cols)+") VALUES ("+",".join("?" for k in cols)+")",[values[k] for k in cols])
                    if not rec["existing"]:
                        conn.execute("UPDATE contas SET pdf_conta=?,atualizado_em=? WHERE id=?",(str(target),stamp(),aid))
            return {"paid":ids,"count":len(ids),"group":group}
        except Exception as exc:
            failures=[]
            for rec in reversed(records):
                if rec["remote_attempt"]:
                    try:
                        if rec["remote_before"] is None:
                            r2_bridge.delete_pdf(rec["id"])
                        else:
                            r2_bridge.write_pdf(rec["id"],rec["remote_before"])
                    except Exception:
                        failures.append("R2 conta "+str(rec["id"]))
                if rec["replaced"]:
                    try:
                        if rec["backup"]:
                            os.replace(rec["backup"],rec["target"])
                        else:
                            rec["target"].unlink(missing_ok=True)
                    except OSError:
                        failures.append("PDF conta "+str(rec["id"])+"; backup "+str(rec["backup"]))
                        rec["backup"]=None
            if failures:
                raise RuntimeError("Nenhuma baixa confirmada; recuperação de arquivos necessária: "+"; ".join(failures)) from exc
            raise
        finally:
            for rec in records:
                rec["temp"].unlink(missing_ok=True)
                if rec["backup"]:
                    rec["backup"].unlink(missing_ok=True)


def pdf_path(account_id, receipt=False):
    with connection() as conn:
        account(conn, account_id)
        if receipt:
            row = conn.execute("SELECT pdf_comprovante FROM pagamentos "
                               "WHERE conta_id=? ORDER BY id DESC LIMIT 1",
                               (account_id,)).fetchone()
            value = row["pdf_comprovante"] if row else ""
        else:
            value = account(conn, account_id)["pdf_conta"]
    path = Path(str(value or "").strip())
    if not value or not path.is_file() or path.suffix.lower() != ".pdf":
        raise FileNotFoundError("Esta conta não possui PDF disponível.")
    return path


# Repete a organizacao documental configurada no app legado.
# A configuracao e compartilhada, mas nao precisamos carregar Qt nem patches.
MESES = (
    "JANEIRO", "FEVEREIRO", "MARÇO", "ABRIL", "MAIO", "JUNHO",
    "JULHO", "AGOSTO", "SETEMBRO", "OUTUBRO", "NOVEMBRO", "DEZEMBRO",
)


def _pasta_documentos_configurada():
    path = APP_DIR / "config_documentos.json"
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
        raw = str(config.get("pasta_base") or "").strip()
        if not raw:
            return None
        base = Path(raw).expanduser()
        if base.name.upper().startswith("BOLETOS ") and re.fullmatch(
            r"BOLETOS\s+\d{4}", base.name, flags=re.IGNORECASE
        ):
            base = base.parent
        return base
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def _nome_pdf_organizado(observacoes, fornecedor):
    # Mesmo criterio do legado: observacoes digitadas viram nome do boleto.
    text = str(observacoes or fornecedor or "BOLETO")
    text = "".join(" " if ch in '<>:"/|?*' or ch == chr(92) or ord(ch) < 32 else ch for ch in text)
    text = " ".join(text.split()).strip().rstrip(".")
    if text.casefold().endswith(".pdf"):
        text = text[:-4].rstrip()
    text = text[:120].strip() or "BOLETO"
    if text.upper() in {"CON", "PRN", "AUX", "NUL", "COM1", "LPT1"}:
        text = "BOLETO " + text
    return text + ".pdf"


def _pdf_destination(account_info, filename, account_id):
    base = _pasta_documentos_configurada()
    if base:
        try:
            due = date.fromisoformat(str(account_info["vencimento"])[:10])
        except (ValueError, KeyError) as exc:
            raise ValueError("Vencimento invalido para organizar o PDF.") from exc
        destination = base / f"BOLETOS {due.year}" / f"{due.month:02d} - {MESES[due.month - 1]}"
        name = _nome_pdf_organizado(
            account_info.get("observacoes"), account_info.get("fornecedor")
        )
    else:
        # Sem pasta-base, manter o PDF na pasta segura local.
        destination = APP_DIR / "documents" / "portatil"
        if account_id is None:
            # NOVO cadastro por PDF: Observacoes define o nome fisico,
            # inclusive sem configurar a pasta de boletos.
            name = _nome_pdf_organizado(account_info.get("observacoes"), filename)
        else:
            # Anexos de contas existentes continuam com o comportamento
            # anterior: nao alterar o nome cadastrado nem renomear PDFs.
            safe = re.sub(r"[^A-Za-z0-9_.-]", "_", Path(filename).name)[:75]
            if not safe.lower().endswith(".pdf"):
                safe += ".pdf"
            name = str(account_id) + "_" + safe
    destination.mkdir(parents=True, exist_ok=True)
    target = destination / name
    index = 1
    while target.exists():
        target = destination / (Path(name).stem + f" ({index})" + ".pdf")
        index += 1
    return target, base is not None


def upload_pdf(account_id, data: bytes, filename: str):
    # Anexar a conta existente também precisa da detecção reforçada de
    # duplicidade. Sem isso um mesmo boleto poderia aparecer em duas contas.
    pdf_workflows.check_pdf(data)
    require_r2_for_pdf_upload()
    with LOCK:
        stage_dir = APP_DIR / "portable_staging"
        stage_dir.mkdir(parents=True, exist_ok=True)
        stage = stage_dir / (secrets.token_hex(12) + ".pdf")
        stage.write_bytes(data)
        target = None
        temp = None
        created = False
        remote_written = False
        remote_before = None
        try:
            with connection() as conn:
                info = account(conn, account_id)
                if r2_bridge.enabled() and r2_bridge.available(account_id):
                    remote_before = r2_bridge.read_pdf(account_id)
                pdf_workflows.check_duplicate(
                    conn, stage, info, exclude_id=account_id,
                    remote_metadata=r2_bridge.metadata if r2_bridge.enabled() else None,
                    remote_read=r2_bridge.read_pdf if r2_bridge.enabled() else None,
                )
            target, organized = _pdf_destination(info, filename, account_id)
            temp = target.with_name("." + target.stem + "_upload_" + secrets.token_hex(6) + ".part")
            shutil.copyfile(stage, temp)
            if target.exists():
                raise RuntimeError("O nome do PDF já está em uso. Tente novamente.")
            os.replace(temp, target)
            created = True
            with connection(write=True) as conn:
                account(conn, account_id)
                conn.execute("UPDATE contas SET pdf_conta=?,atualizado_em=? WHERE id=?",
                             (str(target), stamp(), account_id))
                if r2_bridge.enabled():
                    # Mesmo arquivo aceito na VPS passa a ser a versão atual
                    # no R2. O nome/ID da conta é estável entre substituições.
                    r2_bridge.write_pdf(account_id, data)
                    remote_written = True
        except Exception:
            if remote_written:
                try:
                    if remote_before is None:
                        r2_bridge.delete_pdf(account_id)
                    else:
                        r2_bridge.write_pdf(account_id, remote_before)
                except Exception:
                    pass
            if temp is not None:
                temp.unlink(missing_ok=True)
            if created and target is not None:
                target.unlink(missing_ok=True)
            raise
        finally:
            stage.unlink(missing_ok=True)
    return {"name": target.name, "folder": str(target.parent),
            "organized": organized}


def get_mobile_link():
    # Na VPS, link mobile usa exatamente a mesma origem HTTPS e o mesmo banco.
    # Windows antigo mantem seu fluxo legado ate redirecionamento para VPS.
    central_origin = os.environ.get("CONTAS_PUBLIC_ORIGIN", "").strip()
    if central_origin.startswith("https://"):
        return central_origin.rstrip("/") + "/mobile/"
    sys.path.insert(0, str(ROOT / "source_current"))
    from controle_contas.cloud_sync import get_cloud_private_link
    link = get_cloud_private_link()
    if not link:
        raise ValueError("Acesso mobile ainda não está configurado.")
    return link


class ApiError(Exception):
    def __init__(self, code, message):
        self.code, self.message = code, message


class LocalServer(ThreadingHTTPServer):
    # As threads de requisição devem terminar ANTES de fechar sockets/banco
    # nos testes e no reinício do portátil; não abandonar handlers em daemon.
    daemon_threads = False
    block_on_close = True


class Handler(BaseHTTPRequestHandler):
    server_version = "ControleContasPortable/1.0"

    def log_message(self, *_args):
        return

    def _send(self, data: bytes, status_code=200, mime="application/json; charset=utf-8", filename=None):
        self.send_response(status_code)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        if filename:
            self.send_header("Content-Disposition", 'attachment; filename="'+filename+'"')
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; script-src 'self'; style-src 'self'; "
                         "img-src 'self' data:; object-src 'none'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, obj, code=200):
        self._send(json.dumps(obj, ensure_ascii=False).encode("utf-8"), code)

    def _drain_rejected_post(self):
        """Consome apenas corpos pequenos de POSTs rejeitados antes de responder.

        No Windows, fechar o socket com dados da requisição ainda pendentes
        pode gerar WinError 10053 antes de o cliente receber o HTTP 403.
        O prazo curto impede que um cliente incompleto bloqueie o servidor.
        """
        if self.command != "POST":
            return
        try:
            length = int(self.headers.get("Content-Length") or "0")
            if not 0 < length <= 8192:
                return
            previous_timeout = self.connection.gettimeout()
            self.connection.settimeout(0.25)
            try:
                self.rfile.read(length)
            finally:
                self.connection.settimeout(previous_timeout)
        except (ValueError, OSError):
            # O cliente continua não autorizado mesmo se interromper o envio.
            pass

    def _check(self, writing=False):
        origin = self.headers.get("Origin", "")
        expected = os.environ.get("CONTAS_PUBLIC_ORIGIN") or f"http://{HOST}:{PORT}"
        if origin and origin != expected:
            self._drain_rejected_post()
            raise ApiError(403, "Origem não autorizada.")
        if self.headers.get("X-Local-Token", "") != TOKEN:
            self._drain_rejected_post()
            raise ApiError(403, "Sessão inválida. Reabra pelo iniciador.")
        if writing:
            content_type = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
            allowed = {"application/json", "application/pdf"}
            route = urlsplit(self.path).path
            # Imagens só são autorizadas no envio/conferência de comprovante.
            # Todas as demais rotas continuam exigindo seus formatos usuais.
            if re.fullmatch(
                r"/api/accounts/[0-9]+/(verify-receipt|pay-with-receipt)", route
            ):
                allowed.update(receipt_images.IMAGE_TYPES)
            if content_type not in allowed:
                raise ApiError(415, "Formato não aceito.")
    
    def _body(self, max_bytes=64_000):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError as exc:
            raise ApiError(400, "Tamanho inválido.") from exc
        if length < 2 or length > max_bytes:
            raise ApiError(413, "Dados muito grandes ou vazios.")
        try:
            obj = json.loads(self.rfile.read(length))
        except (ValueError, UnicodeError) as exc:
            raise ApiError(400, "JSON inválido.") from exc
        if not isinstance(obj, dict):
            raise ApiError(400, "Objeto esperado.")
        return obj

    def _handle(self):
        try:
            route = urlsplit(self.path).path
            if self.command == "GET" and route == "/auth/callback":
                # Endpoint exclusivamente para retorno do OAuth autorizado.
                # Nunca devolve token, codigo de autorizacao ou chave da API.
                try:
                    AI_ASSIST.finish(urlsplit(self.path).query)
                    html = "<h2>ChatGPT conectado ao Controle de Contas.</h2><p>Pode fechar esta aba e voltar ao aplicativo.</p>"
                except Exception:
                    html = "<h2>Conexão não concluída.</h2><p>Volte ao aplicativo e tente conectar novamente.</p>"
                self._send(("<!doctype html><html lang='pt-BR'><meta charset='utf-8'><title>Conectar ChatGPT</title><body>"
                            + html + "</body></html>").encode("utf-8"),
                           mime="text/html; charset=utf-8")
                return
            if self.command == "GET" and route == "/health":
                # Apenas metadado de versao: nunca expor contas nem tokens.
                self._json({"online": True, "revision": SOURCE_REVISION})
                return
            if self.command == "GET" and route == "/":
                # Um endereco: browser de celular recebe interface mobile;
                # desktop recebe a interface original (mesmo banco VPS).
                ua = self.headers.get("User-Agent", "").lower()
                if any(name in ua for name in ("android", "iphone", "ipad", "ipod", "mobile")) and \
                        "desktop=1" not in urlsplit(self.path).query:
                    self.send_response(302)
                    self.send_header("Location", "/mobile/")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                # HTML tem acesso exclusivo ao token; nenhuma API aceita chamadas
                # de outro site, formulários sem token ou fetch de outra origem.
                html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
                bootstrap = (f"<script>window.__CONTAS_TOKEN__="
                             f"{json.dumps(TOKEN)};</script>")
                # Script inline permitido apenas por nonce CSP temporário.
                nonce = secrets.token_urlsafe(16)
                bootstrap = bootstrap.replace("<script>", f'<script nonce="{nonce}">')
                body = html.replace("<!--LOCAL_AUTH-->", bootstrap).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Security-Policy",
                                 f"default-src 'self'; script-src 'self' 'nonce-{nonce}'; "
                                 "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                                 "object-src 'none'; frame-ancestors 'none'")
                self.end_headers()
                self.wfile.write(body)
                return
            if self.command == "GET" and route in ("/mobile", "/mobile/", "/mobile/index.html"):
                html = (MOBILE_DIR / "index.html").read_text(encoding="utf-8")
                for old, new in (
                    ('href="/api/manifest"', 'href="/mobile/manifest.json"'),
                    ('href="/icon.svg', 'href="/mobile/icon.svg'),
                    ('href="/styles.css', 'href="/mobile/styles.css'),
                    ('src="/app.js', 'src="/mobile/app.js'),
                ):
                    html = html.replace(old, new)
                nonce = secrets.token_urlsafe(16)
                bootstrap = (
                    '<script nonce="' + nonce + '">window.__CONTAS_VPS__=true;'
                    'window.__CONTAS_TOKEN__=' + json.dumps(TOKEN) + ';</script>'
                )
                html = html.replace("</head>", bootstrap + "</head>", 1)
                body = html.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Security-Policy",
                    f"default-src 'self'; script-src 'self' 'nonce-{nonce}'; "
                    "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
                    "connect-src 'self'; object-src 'none'; frame-ancestors 'none'")
                self.end_headers()
                self.wfile.write(body)
                return
            if self.command == "GET" and route in (
                "/mobile/app.js", "/mobile/styles.css", "/mobile/icon.svg",
                "/mobile/manifest.json"
            ):
                filename = route.rsplit("/", 1)[-1]
                mime = {
                    "app.js": "text/javascript; charset=utf-8",
                    "styles.css": "text/css; charset=utf-8",
                    "icon.svg": "image/svg+xml",
                    "manifest.json": "application/manifest+json",
                }[filename]
                if filename == "manifest.json":
                    manifest = json.loads((MOBILE_DIR / filename).read_text(encoding="utf-8"))
                    manifest["start_url"] = "/mobile/"
                    manifest["scope"] = "/mobile/"
                    self._send(json.dumps(manifest).encode("utf-8"), mime=mime)
                else:
                    self._send((MOBILE_DIR / filename).read_bytes(), mime=mime)
                return
            if self.command == "GET" and route == "/app.js":
                self._send((WEB_DIR / "app.js").read_bytes(), mime="text/javascript; charset=utf-8")
                return
            if self.command == "GET" and route == "/search.svg":
                self._send((WEB_DIR / "search.svg").read_bytes(), mime="image/svg+xml")
                return
            if self.command == "GET" and route.startswith("/icons/"):
                name = route.removeprefix("/icons/")
                if not re.fullmatch(r"[a-z][a-z0-9-]{0,30}\.svg", name):
                    raise ApiError(404, "Ícone não encontrado.")
                path = ICONS_DIR / name
                if not path.is_file():
                    raise ApiError(404, "Ícone não encontrado.")
                self._send(path.read_bytes(), mime="image/svg+xml")
                return
            if route.startswith("/api/agent/"):
                # A sincronizacao PC -> VPS tem um token proprio. NUNCA usar
                # o token do navegador para permitir envio de PDF ao R2.
                # O Caddy existente define Origin no proxy mesmo para
                # agentes Windows. A autenticacao aqui e SOMENTE por token
                # de agente exclusivo (nunca exposto ao navegador).
                if not r2_bridge.verify_agent_token(self.headers.get("X-Agent-Token", "")):
                    raise ApiError(403, "Agente de PDFs nao autorizado.")
                if self.command == "GET" and route == "/api/agent/pending":
                    with connection() as conn:
                        ids = conn.execute(
                            """SELECT c.id FROM contas c
                               WHERE NOT EXISTS (
                                 SELECT 1 FROM pagamentos p
                                 WHERE p.conta_id=c.id
                                   AND p.data_pagamento IS NOT NULL
                                   AND TRIM(p.data_pagamento)<>''
                               ) ORDER BY c.id"""
                        ).fetchall()
                    result = []
                    for row in ids:
                        aid = int(row["id"])
                        meta = r2_bridge.metadata(aid)
                        result.append({"id": aid, "r2_hash": (meta or {}).get("hash", "")})
                    self._json({"ok": True, "pending": result})
                    return
                agent_pdf = re.fullmatch(r"/api/agent/pdf/(\d+)", route)
                if agent_pdf and self.command == "POST":
                    try:
                        size = int(self.headers.get("Content-Length") or "0")
                    except ValueError as exc:
                        raise ApiError(400, "Tamanho invalido.") from exc
                    if size < 5 or size > r2_bridge.MAX_PDF:
                        raise ApiError(413, "PDF deve ter no maximo 30 MB.")
                    account_id = int(agent_pdf.group(1))
                    with connection() as conn:
                        account(conn, account_id)
                        paid = conn.execute(
                            """SELECT 1 FROM pagamentos WHERE conta_id=?
                               AND data_pagamento IS NOT NULL
                               AND TRIM(data_pagamento)<>'' LIMIT 1""",
                            (account_id,)
                        ).fetchone()
                    if paid:
                        raise ApiError(409, "Conta paga: nunca enviar PDF ao R2.")
                    content = self.rfile.read(size)
                    if len(content) != size:
                        raise ApiError(400, "PDF incompleto.")
                    pdf_workflows.check_pdf(content)
                    supplied_hash = self.headers.get("X-Pdf-Sha256", "")
                    if supplied_hash and supplied_hash != hashlib.sha256(content).hexdigest():
                        raise ApiError(400, "Hash do arquivo nao confere.")
                    with LOCK:
                        # Segunda validacao apos receber, para nao subir PDF
                        # pago durante uma operacao concorrente.
                        with connection() as conn:
                            if conn.execute(
                                """SELECT 1 FROM pagamentos WHERE conta_id=?
                                   AND data_pagamento IS NOT NULL
                                   AND TRIM(data_pagamento)<>'' LIMIT 1""",
                                (account_id,)
                            ).fetchone():
                                raise ApiError(409, "Pagamento confirmado durante upload.")
                        upload = r2_bridge.write_pdf(account_id, content)
                    self._json({"ok": True, **upload})
                    return
                raise ApiError(404, "Endpoint do agente nao encontrado.")
            if route.startswith("/api/"):
                # Copiar codigo no mobile e POST sem corpo (nao altera pagamento).
                no_body_mobile_copy = (
                    self.command == "POST"
                    and re.fullmatch(r"/api/mobile/copied/[0-9]+", route)
                )
                self._check(writing=self.command == "POST" and not no_body_mobile_copy)
                parts = route.strip("/").split("/")
                if self.command == "GET" and route == "/api/ai/status":
                    self._json({"ok": True, **AI_ASSIST.status()})
                    return
                if self.command == "POST" and route == "/api/ai/consent":
                    data = self._body()
                    if not isinstance(data.get("enabled"), bool):
                        raise ApiError(400, "Consentimento inválido.")
                    self._json({"ok": True, **AI_ASSIST.consent(
                        data["enabled"],
                        auto_holerites=data.get("auto_holerites")
                    )})
                    return
                if self.command == "POST" and route == "/api/ai/connect":
                    self._body()
                    self._json({"ok": True, **AI_ASSIST.begin()})
                    return
                if self.command == "POST" and route == "/api/ai/disconnect":
                    self._body()
                    self._json({"ok": True, **AI_ASSIST.disconnect()})
                    return
                if self.command == "POST" and route == "/api/ai/correct":
                    payload = self._body()
                    if not AI_ASSIST.status()["enabled"]:
                        raise ApiError(409, "Conecte e autorize o ChatGPT antes de pedir uma correção.")
                    current = payload.get("fields")
                    if not isinstance(current, dict):
                        raise ApiError(400, "Dados atuais do formulário não encontrados.")
                    # Usar apenas PDFs vinculados a uma previa legitima ou
                    # cadastro local; nunca confiar em caminhos enviados pelo browser.
                    ticket = payload.get("ticket")
                    account_id = payload.get("account_id")
                    if isinstance(ticket, str) and ticket:
                        pdf_file, _name, _original_ocr = pdf_workflows.take_preview(ticket)
                    elif isinstance(account_id, int) and not isinstance(account_id, bool) and account_id > 0:
                        pdf_file = pdf_path(account_id)
                    else:
                        raise ApiError(400, "Abra um formulário com PDF para corrigir com GPT.")
                    correction = AI_ASSIST.correct(pdf_file, current)
                    self._json({"ok": True, **correction})
                    return
                if self.command == "POST" and route == "/api/batch/prepare-send":
                    self._json({"ok": True, **prepare_batch_send(self._body())})
                    return
                if self.command == "POST" and route == "/api/batch/confirm-send":
                    self._json({"ok": True, **confirm_batch_send(self._body())})
                    return
                if self.command == "POST" and route == "/api/staff/restore-legacy-discount":
                    self._json({"ok":True, **restore_legacy_staff_discount(self._body())})
                    return
                if self.command == "POST" and route == "/api/staff/manual-credit":
                    self._json({"ok":True, **create_staff_manual_credit(self._body())})
                    return
                if self.command == "POST" and route == "/api/staff/payment-send":
                    self._json({"ok": True, **staff_payment_send(self._body())})
                    return
                if self.command == "POST" and route == "/api/batch/pay":
                    self._json({"ok": True, **batch_pay(self._body())})
                    return
                if self.command == "POST" and route == "/api/batch/suggest":
                    self._json({"ok": True, **batch_suggest(self._body())})
                    return
                if self.command == "POST" and route == "/api/batch/pay-with-receipt":
                    size=int(self.headers.get("Content-Length") or 0)
                    if size<5 or size>pdf_workflows.MAX_PDF:
                        raise ApiError(413,"Comprovante deve ter até 30 MB.")
                    try:
                        ids=json.loads(self.headers.get("X-Receipt-Account-Ids") or "[]")
                    except ValueError as exc:
                        raise ApiError(400,"Seleção inválida.") from exc
                    self._json({"ok":True,**register_compound_receipt(ids,self.headers.get("X-Paid-Date") or "",self.rfile.read(size))})
                    return
                if self.command == "POST" and route == "/api/receipts/eligible":
                    try:
                        size = int(self.headers.get("Content-Length") or 0)
                    except ValueError as exc:
                        raise ApiError(400, "Tamanho inválido.") from exc
                    if size < 5 or size > pdf_workflows.MAX_PDF:
                        raise ApiError(413, "Comprovante deve ter até 30 MB.")
                    self._json({"ok": True, **eligible_receipt_accounts(self.rfile.read(size))})
                    return
                if self.command == "POST" and route == "/api/receipts/identify":
                    try:
                        size = int(self.headers.get("Content-Length") or 0)
                    except ValueError as exc:
                        raise ApiError(400, "Tamanho inválido.") from exc
                    if size < 5 or size > pdf_workflows.MAX_PDF:
                        raise ApiError(413, "Comprovante deve ter até 30 MB.")
                    result = identify_receipt(self.rfile.read(size))
                    self._json({"ok": True, **result})
                    return
                if self.command == "POST" and route == "/api/pdf-review/page":
                    # Authenticated, read-only preview. No browser PDF plugin,
                    # no OCR, no external service, and no new account.
                    import base64
                    import fitz
                    payload = self._body()
                    page_no = payload.get("page", 1)
                    if type(page_no) is not int or not 1 <= page_no <= 100000:
                        raise ApiError(400, "Página inválida.")
                    ticket = payload.get("ticket")
                    aid = payload.get("account_id")
                    if isinstance(ticket, str) and ticket:
                        path, _, _ = pdf_workflows.take_preview(ticket)
                        data = path.read_bytes()
                    elif type(aid) is int and aid > 0:
                        with connection() as conn:
                            account(conn, aid)
                        try:
                            data = pdf_path(aid).read_bytes()
                        except FileNotFoundError:
                            if not r2_bridge.enabled():
                                raise
                            data = r2_bridge.read_pdf(aid)
                    else:
                        raise ApiError(400, "Documento de conferência não informado.")
                    pdf_workflows.check_pdf(data)
                    with fitz.open(stream=data, filetype="pdf") as doc:
                        if doc.needs_pass:
                            raise ApiError(400, "PDF protegido por senha.")
                        if page_no > doc.page_count:
                            raise ApiError(400, "Página fora do documento.")
                        page = doc[page_no - 1]
                        rect = page.rect
                        if rect.width <= 0 or rect.height <= 0:
                            raise ApiError(400, "Página com tamanho inválido.")
                        scale = min(2.5, (6000000 / (rect.width * rect.height)) ** 0.5,
                                    3500 / max(rect.width, rect.height))
                        pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale),
                                              colorspace=fitz.csRGB, alpha=False)
                        image = base64.b64encode(pix.tobytes("png")).decode("ascii")
                        self._json({"ok": True, "page": page_no, "pages": doc.page_count,
                                    "image": image})
                    return
                if self.command == "POST" and route == "/api/import/preview":
                    try:
                        size = int(self.headers.get("Content-Length") or 0)
                    except ValueError as exc:
                        raise ApiError(400, "Tamanho inválido.") from exc
                    if size < 5 or size > pdf_workflows.MAX_PDF:
                        raise ApiError(413, "O PDF deve ter até 30 MB.")
                    from urllib.parse import unquote
                    filename = unquote(self.headers.get("X-Pdf-Name") or "boleto.pdf")
                    ocr_mode = self.headers.get("X-Ocr-Mode") or "hybrid"
                    if ocr_mode not in {"hybrid", "legacy"}:
                        raise ApiError(400, "Modo OCR não reconhecido.")
                    # OCR SEMPRE local nesta etapa. A IA so executa ao receber
                    # clique explicito no botao "Corrigir com GPT" do formulario.
                    parsed = pdf_workflows.preview(
                        self.rfile.read(size), filename, APP_DIR,
                        lambda pdf_path: pdf_intelligence.analyze_pdf(
                            pdf_path, enhanced=ocr_mode == "hybrid"
                        ),
                    )
                    source_pdf, _source_name, _fields = pdf_workflows.take_preview(
                        parsed["ticket"]
                    )
                    with connection() as conn:
                        staff = holerites.get_employees(conn)
                    parsed["holerite_sugestao"] = holerites.detect_from_document(
                        filename, source_pdf, parsed.get("fields"), employees=staff
                    )
                    suggested_name = holerites.simplify(parsed["holerite_sugestao"].get("funcionario_sugestao"))
                    recognized = [e for e in staff if suggested_name and
                                  holerites.simplify(e["nome"]) == suggested_name]
                    known_employee = len(recognized) == 1
                    # IA opcional: somente se o usuário tiver ATIVADO a
                    # identificação automática de holerites e autorizado
                    # o envio das imagens do documento à OpenAI.
                    settings = AI_ASSIST.status()
                    if (parsed["holerite_sugestao"]["detected"] and
                            not known_employee and settings.get("auto_holerites") and settings["consented"]):
                        try:
                            name_by_ai = AI_ASSIST.payroll_name(source_pdf)
                        except Exception:
                            # Erro da IA nunca bloqueia a importação do PDF.
                            name_by_ai = ""
                            parsed["holerite_ia_indisponivel"] = True
                        if name_by_ai:
                            parsed["holerite_sugestao"]["funcionario_sugestao"] = name_by_ai
                            parsed["holerite_sugestao"]["origem_sugestao"] = "IA visual do documento"
                    self._json({"ok": True, **parsed})
                    return
                if self.command == "POST" and route == "/api/import/commit":
                    self._json({"ok": True, **create_account_from_preview(self._body())})
                    return
                if self.command == "POST" and route == "/api/import/cancel":
                    ticket = str(self._body().get("ticket") or "")
                    pdf_workflows.consume_preview(ticket)
                    self._json({"ok": True, "cancelled": True})
                    return
                if self.command == "GET" and route == "/api/contas":
                    # A MESMA base da versao desktop; nunca acessar D1.
                    with connection() as conn:
                        self._json(mobile_vps.listing(conn, status, r2_bridge.available))
                    return
                mobile_pdf = re.fullmatch(r"/api/pdf/(\d+)/(meta|page/(\d+))", route)
                if self.command == "GET" and mobile_pdf:
                    aid = int(mobile_pdf.group(1))
                    with connection() as conn:
                        if not mobile_vps.mobile_account_visible(conn, aid):
                            raise ApiError(404, "PDF indisponivel no mobile.")
                    original = r2_bridge.read_pdf(aid)
                    import fitz
                    with fitz.open(stream=original, filetype="pdf") as doc:
                        if mobile_pdf.group(2) == "meta":
                            self._json({"ok": True, "paginas": doc.page_count,
                                        "nome": f"conta-{aid}.pdf"})
                        else:
                            index = int(mobile_pdf.group(3))
                            if index < 1 or index > doc.page_count:
                                raise ApiError(404, "Pagina inexistente.")
                            pix = doc.load_page(index - 1).get_pixmap(
                                matrix=fitz.Matrix(1.55, 1.55), alpha=False
                            )
                            self._send(pix.tobytes("jpeg", jpg_quality=80),
                                       mime="image/jpeg")
                    return
                mobile_copy = re.fullmatch(r"/api/mobile/copied/([0-9]+)", route)
                if self.command == "POST" and mobile_copy:
                    with connection() as conn:
                        payload = mobile_vps.copied(conn, int(mobile_copy.group(1)))
                    if payload is None:
                        raise ApiError(404, "Conta em aberto nao encontrada.")
                    self._json(payload)
                    return
                if self.command == "POST" and route == "/api/export/excel":
                    # Somente os IDs exibidos na lista filtrada são exportados.
                    # Buscar os dados REAIS no banco, nunca confiar em valores
                    # enviados pelo navegador nem alterar qualquer lançamento.
                    options = self._body(max_bytes=128_000)
                    raw_ids = options.get("ids")
                    if (not isinstance(raw_ids, list) or not raw_ids or
                            len(raw_ids) > excel_export.MAX_ROWS or
                            any(type(aid) is not int or aid <= 0 for aid in raw_ids) or
                            len(set(raw_ids)) != len(raw_ids)):
                        raise ApiError(400, "Lista de exportação inválida ou muito grande.")
                    rows = export_account_rows(raw_ids)
                    description = str(options.get("label") or "Lista filtrada")[:120]
                    content = excel_export.build_xlsx(rows, label=description)
                    self._send(content, mime=excel_export.MIME_TYPE, filename="CONTAS_"+date.today().isoformat()+".xlsx")
                    return
                if self.command == "POST" and route == "/api/holerites/identificar":
                    # O nome é lido por IA apenas com conexão e consentimento
                    # já autorizados. A origem é um ticket de importação do
                    # usuário, jamais um caminho arbitrário recebido da web.
                    payload = self._body()
                    if not AI_ASSIST.status()["enabled"] or not AI_ASSIST.status()["consented"]:
                        raise ApiError(409, "Conecte e autorize o ChatGPT para identificar o nome com IA.")
                    ticket = payload.get("ticket")
                    if not isinstance(ticket, str) or not ticket:
                        raise ApiError(400, "Importe o PDF do holerite novamente.")
                    source_pdf, _, _ = pdf_workflows.take_preview(ticket)
                    proposed = AI_ASSIST.payroll_name(source_pdf)
                    self._json({
                        "ok": True,
                        "funcionario_nome": holerites.valid_employee_name(proposed),
                        "origem": "IA do holerite"
                    })
                    return
                if self.command == "GET" and route == "/api/holerites":
                    # As contas já vêm em /api/accounts. Evitar listar
                    # todos os PDFs no R2 novamente só para abrir a aba.
                    with connection() as conn:
                        employees = holerites.get_employees(conn)
                    self._json({"ok": True, "funcionarios": employees})
                    return
                if self.command == "POST" and route == "/api/holerites/funcionarios":
                    payload = self._body()
                    with LOCK, connection(write=True) as conn:
                        employee_id = holerites.save_employee(conn, payload)
                    self._json({"ok": True, "id": employee_id})
                    return
                if self.command == "GET" and route == "/api/windows/pdf-manifest":
                    # A reconciliação é somente leitura e usa a mesma
                    # sessão autenticada das contas. Não expõe caminhos da VPS.
                    with connection() as conn:
                        manifest = windows_reconcile.pdf_manifest(conn, r2_bridge)
                    self._json({"ok": True, **manifest})
                    return
                if self.command == "GET" and route == "/api/accounts":
                    self._json({"ok": True, **list_accounts()})
                    return
                if self.command == "GET" and route == "/api/health":
                    # Nao mostrar "Cloudflare desconectado" no modo VPS:
                    # o mobile agora le a MESMA base do desktop diretamente.
                    if os.environ.get("CONTAS_PUBLIC_ORIGIN", "").startswith("https://"):
                        mobile_state = {
                            "configured": True, "running": True,
                            "backend": "VPS central (mesmo banco)"
                        }
                    else:
                        mobile_state = sync_runtime.status()
                    self._json({"ok": True, "db": DB_PATH.is_file(),
                                "mobile": mobile_state})
                    return
                if self.command == "POST" and route == "/api/mobile/reconnect":
                    self._body()
                    if os.environ.get("CONTAS_PUBLIC_ORIGIN", "").startswith("https://"):
                        current_mobile = {
                            "configured": True, "running": True,
                            "backend": "VPS central (mesmo banco)"
                        }
                    else:
                        current_mobile = sync_runtime.ensure_running()
                    self._json({"ok": True, "mobile": current_mobile})
                    return
                if self.command == "POST" and route == "/api/settings/account-scope-label":
                    self._json({"ok": True, **rename_account_scope(self._body())})
                    return
                if self.command == "GET" and route == "/api/settings/folder":
                    self._json({"ok": True, **get_document_folder()})
                    return
                if self.command == "POST" and route == "/api/settings/folder":
                    self._json({"ok": True, **set_document_folder(self._body())})
                    return
                if self.command == "GET" and route == "/api/mobile-link":
                    self._json({"ok": True, "url": get_mobile_link()})
                    return
                if self.command == "POST" and route == "/api/control/stop":
                    self._body()
                    self._json({"ok": True, "message": "Servidor portátil finalizando."})
                    threading.Thread(target=self.server.shutdown, daemon=True).start()
                    return
                if len(parts) >= 3 and parts[:2] == ["api", "accounts"]:
                    try:
                        account_id = int(parts[2])
                        if account_id <= 0:
                            raise ValueError()
                    except ValueError as exc:
                        raise ApiError(400, "ID inválido.") from exc
                    op = parts[3] if len(parts) == 4 else ""
                    if self.command == "GET" and op == "send-history":
                        with connection() as conn:
                            self._json({"ok":True, **send_history(conn,account_id)})
                        return
                    if self.command == "GET" and op == "analyze":
                        mode = urlsplit(self.path).query
                        if mode not in ("", "mode=legacy", "mode=hybrid"):
                            raise ApiError(400, "Modo OCR não reconhecido.")
                        with connection() as conn:
                            rec = account(conn, account_id)
                            paid = conn.execute(
                                """SELECT 1 FROM pagamentos
                                   WHERE conta_id=? AND data_pagamento IS NOT NULL
                                     AND TRIM(data_pagamento)<>'' LIMIT 1""",
                                (account_id,)
                            ).fetchone()
                        local_pdf = Path(str(rec.get("pdf_conta") or ""))
                        if local_pdf.is_file():
                            analysis = pdf_intelligence.analyze_pdf(
                                local_pdf, enhanced=mode != "mode=legacy"
                            )
                        elif r2_bridge.available(account_id):
                            with r2_bridge.temp_pdf(r2_bridge.read_pdf(account_id)) as tmp:
                                analysis = pdf_intelligence.analyze_pdf(
                                    tmp, enhanced=mode != "mode=legacy"
                                )
                        else:
                            raise FileNotFoundError("PDF nao disponivel nesta conta.")
                        self._json({"ok": True, **analysis})
                        return
                    if self.command == "GET" and op == "pdf-image":
                        # Mesma autenticacao que o PDF; não expor esta imagem
                        # publicamente nem gravar arquivos temporarios no disco.
                        with connection() as conn:
                            rec = account(conn, account_id)
                            paid = conn.execute(
                                """SELECT 1 FROM pagamentos WHERE conta_id=?
                                   AND data_pagamento IS NOT NULL
                                   AND TRIM(data_pagamento)<>'' LIMIT 1""",
                                (account_id,)
                            ).fetchone()
                        local_pdf = Path(str(rec.get("pdf_conta") or ""))
                        if local_pdf.is_file() and local_pdf.suffix.lower() == ".pdf":
                            data = local_pdf.read_bytes()
                        elif not paid:
                            try:
                                data = r2_bridge.read_pdf(account_id)
                            except r2_bridge.R2Unavailable:
                                raise FileNotFoundError(
                                    "PDF não disponível na VPS ou no R2. "
                                    "Sincronize primeiro o arquivo do Windows."
                                ) from None
                        else:
                            raise FileNotFoundError(
                                "PDF pago disponível somente na pasta do Windows."
                            )
                        image = pdf_clipboard.first_page_png(data)
                        self._send(image, mime="image/png")
                        return
                    if self.command == "GET" and op == "pdf":
                        receipt = urlsplit(self.path).query == "receipt=1"
                        if receipt:
                            content = pdf_path(account_id, receipt=True).read_bytes()
                        else:
                            with connection() as conn:
                                rec = account(conn, account_id)
                                paid = conn.execute(
                                    """SELECT 1 FROM pagamentos
                                       WHERE conta_id=? AND data_pagamento IS NOT NULL
                                         AND TRIM(data_pagamento)<>'' LIMIT 1""",
                                    (account_id,)
                                ).fetchone()
                            local_pdf = Path(str(rec.get("pdf_conta") or ""))
                            if local_pdf.is_file():
                                content = local_pdf.read_bytes()
                            else:
                                # Recuperação retroativa também para contas
                                # já pagas cuja cópia local não esteja na VPS.
                                content = r2_bridge.read_pdf(account_id)
                        self._send(content, mime="application/pdf")
                        return
                    if self.command == "POST" and op == "verify-receipt":
                        try:
                            size = int(self.headers.get("Content-Length") or 0)
                        except ValueError as exc:
                            raise ApiError(400, "Tamanho inválido.") from exc
                        if size < 5 or size > pdf_workflows.MAX_PDF:
                            raise ApiError(413, "Comprovante deve ter até 30 MB.")
                        original = self.rfile.read(size)
                        pdf_bytes, is_image = receipt_images.normalize_receipt(
                            original, self.headers.get("Content-Type", "")
                        )
                        checked = check_receipt_for_account(account_id, pdf_bytes)
                        if is_image and checked["status"] != "conflict":
                            # Uma imagem transformada em PDF não traz texto
                            # selecionável. Não fingir conferência automática:
                            # exigir aprovação visual antes de registrar.
                            checked["manual_required"] = True
                            checked["reason"] = (
                                checked["reason"] +
                                " Imagem convertida para PDF. Confira o comprovante "
                                "e confirme manualmente a associação."
                            )
                        self._json({"ok": True, **{
                            key: value for key, value in checked.items()
                            if key not in ("sha256", "e2e")
                        }})
                        return
                    if self.command == "POST" and op == "pay-with-receipt":
                        try:
                            size = int(self.headers.get("Content-Length") or 0)
                        except ValueError as exc:
                            raise ApiError(400, "Tamanho inválido.") from exc
                        if size < 5 or size > pdf_workflows.MAX_PDF:
                            raise ApiError(413, "Comprovante deve ter até 30 MB.")
                        paid_on = self.headers.get("X-Paid-Date") or ""
                        pdf_bytes, is_image = receipt_images.normalize_receipt(
                            self.rfile.read(size), self.headers.get("Content-Type", "")
                        )
                        self._json({"ok": True, **register_payment_with_receipt(
                            account_id, paid_on, pdf_bytes,
                            manual_confirmed=self.headers.get("X-Receipt-Manual-Confirmed") == "yes",
                            auto_verified=self.headers.get("X-Receipt-Auto-Verified") == "yes",
                            eligible_confirmed=self.headers.get("X-Receipt-Eligible-Confirmed") == "yes",
                            image_origin=is_image
                        )})
                        return
                    if self.command == "POST" and op == "upload-pdf":
                        try:
                            size = int(self.headers.get("Content-Length") or 0)
                        except ValueError as exc:
                            raise ApiError(400, "Tamanho inválido.") from exc
                        if size < 5 or size > 30 * 1024 * 1024:
                            raise ApiError(413, "O PDF deve ter até 30 MB.")
                        from urllib.parse import unquote
                        filename = unquote(self.headers.get("X-Pdf-Name") or "documento.pdf")
                        result = upload_pdf(account_id, self.rfile.read(size), filename)
                        self._json({"ok": True, **result})
                        return
                    if self.command == "POST":
                        data = self._body()
                        if op == "edit":
                            result = {"saved": True, **edit_account(account_id, data)}
                        elif op == "delete":
                            remove_account(account_id)
                            result = {"deleted": True}
                        elif op == "holerite":
                            with LOCK, connection(write=True) as conn:
                                account(conn, account_id)
                                holerites.assign(conn, account_id, data)
                            result = {"saved": True}
                        elif op == "prepare-send":
                            result = prepare_send(account_id)
                        elif op == "confirm-send":
                            result = {"sent_at": confirm_send(account_id, data.get("nonce"))}
                        elif op == "pay":
                            register_payment(account_id, data)
                            result = {"paid": True}
                        elif op == "cancel-suggestion":
                            sys.path.insert(0, str(ROOT / "source_current"))
                            from controle_contas.cloud_sync import cancel_payment_suggestion
                            response = cancel_payment_suggestion(account_id)
                            if response.get("ok") is False:
                                raise RuntimeError(
                                    str(response.get("erro") or "A nuvem rejeitou o cancelamento.")
                                )
                            result = {"cancelled": True}
                        elif op == "suggest":
                            # Usa a mesma rotina de Cloudflare do app original.
                            sys.path.insert(0, str(ROOT / "source_current"))
                            from controle_contas.cloud_sync import suggest_payment
                            response = suggest_payment(account_id)
                            if response.get("ok") is False:
                                raise RuntimeError(str(response.get("erro") or "Nuvem rejeitou a sugestão."))
                            result = {"suggested": True}
                        else:
                            raise ApiError(404, "Operação desconhecida.")
                        self._json({"ok": True, **result})
                        return
                if self.command == "POST" and route == "/api/accounts":
                    self._json({"ok": True, "id": create_account(self._body())})
                    return
            raise ApiError(404, "Recurso não encontrado.")
        except ApiError as exc:
            self._json({"ok": False, "error": exc.message}, exc.code)
        except (ValueError, LookupError, FileNotFoundError) as exc:
            self._json({"ok": False, "error": str(exc)}, 400)
        except (pdf_intelligence.ReaderUnavailable,) as exc:
            self._json({"ok": False, "error": str(exc)}, 503)
        except (sqlite3.Error, OSError, RuntimeError) as exc:
            self._json({"ok": False, "error": str(exc)}, 500)

    def do_GET(self):
        self._handle()

    def do_POST(self):
        self._handle()


def _reconcile_historical_r2():
    """Repassa aos poucos PDFs legados ainda ausentes do R2.

    Só adiciona chaves faltantes. Nunca sobrescreve um PDF atual nem altera
    pagamentos. Rodar fora das requisições para não travar o navegador.
    """
    if not r2_bridge.enabled():
        return
    for _ in range(1000):
        try:
            with connection() as conn:
                report = windows_reconcile.upload_missing_to_r2(
                    conn, r2_bridge, max_uploads=25
                )
            if report["uploaded"]:
                print("CONTAS 4 R2 retroativo:", report, flush=True)
            if not report["remaining"] or report["uploaded"] == 0:
                break
            time.sleep(2)
        except Exception as exc:
            print("AVISO: reconciliação R2 adiada:", type(exc).__name__, flush=True)
            break


def main():
    pdf_workflows.cleanup_staging(APP_DIR)
    if not DB_PATH.is_file():
        print("Banco original não encontrado:", DB_PATH)
        print("O modo portátil não cria nem substitui um banco vazio.")
        raise SystemExit(2)
    try:
        httpd = LocalServer((HOST, PORT), Handler)
    except OSError:
        # Se o iniciador for acionado novamente, o servidor existente permanece.
        webbrowser.open(f"http://{HOST}:{PORT}/")
        return
    url = f"http://{HOST}:{PORT}/"
    # A sincronização Cloudflare agora usa processo Python próprio; não chama
    # nem reinstala o EXE desktop. Falha de rede não bloqueia contas locais.
    try:
        mobile = sync_runtime.ensure_running()
        print("Cloudflare mobile:", mobile)
    except (OSError, RuntimeError) as exc:
        print("AVISO: sincronizador mobile não iniciou:", exc)
    print("Controle de Contas web:", url)
    if _async_learning_enabled():
        threading.Thread(target=_learning_worker, daemon=True, name="contas-layout-learning").start()
    if (os.environ.get("CONTAS_PORTABLE_NO_BROWSER") == "1"
            and r2_bridge.enabled()):
        threading.Thread(
            target=_reconcile_historical_r2,
            daemon=True, name="contas4-r2-retroativo"
        ).start()
    if os.environ.get("CONTAS_PORTABLE_NO_BROWSER") != "1":
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
