"""Testes reais da versão portátil em um banco de exemplo, nunca no usuário."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from io import BytesIO
from zipfile import ZipFile
import tempfile
import threading
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from portable_app import server as s


SCHEMA = """
CREATE TABLE contas (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  fornecedor TEXT NOT NULL, documento TEXT, pagador TEXT, referencia TEXT,
  valor REAL NOT NULL, vencimento TEXT NOT NULL, codigo_pagamento TEXT,
  tipo_pagamento TEXT, observacoes TEXT, criado_em TEXT, atualizado_em TEXT,
  enviado_pagamento_em TEXT, pdf_conta TEXT
);
CREATE TABLE pagamentos(
  id INTEGER PRIMARY KEY AUTOINCREMENT,conta_id INTEGER NOT NULL,
  valor_pago REAL NOT NULL,data_pagamento TEXT,beneficiario TEXT,
  documento_beneficiario TEXT,pdf_comprovante TEXT,resultado_conferencia TEXT,
  detalhes_conferencia TEXT,criado_em TEXT,atualizado_em TEXT
);
"""


class PortableDataTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(prefix="cc_portable_test_")
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.data = self.root / "data"
        self.data.mkdir()
        self.db = self.data / "controle_contas.db"
        with closing(sqlite3.connect(self.db)) as conn:
            conn.executescript(SCHEMA)
            conn.execute(
                "INSERT INTO contas (fornecedor,valor,vencimento,observacoes,"
                "codigo_pagamento,criado_em,atualizado_em,enviado_pagamento_em)"
                " VALUES (?,?,?,?,?,?,?,?)",
                ("PROVA SEM PDF", 123.45, date.today().isoformat(),
                 "Teste de cadastro", "123 456 789", s.stamp(), s.stamp(), "")
            )
            conn.commit()
        self.patchers = [
            patch.object(s, "DB_PATH", self.db),
            patch.object(s, "APP_DIR", self.root),
            patch.object(s, "BACKUP_DONE", False),
            patch.object(s, "PENDING", {}),
            patch.object(s, "PENDING_BATCH", {}),
        ]
        for p in self.patchers:
            p.start()
            self.addCleanup(p.stop)

    def test_import_commit_returns_without_waiting_for_ocr_training(self):
        from portable_app import pdf_workflows as flow
        raw = self._real_pdf("BOLETO TESTE FILA RAPIDA")
        fields = {"fornecedor": "FORNECEDOR TESTE", "valor": 150.50,
                  "vencimento": "2026-12-05"}
        preview = flow.preview(raw, "teste.pdf", self.root,
                               lambda path: {"fields": dict(fields)})
        with patch.object(s, "_async_learning_enabled", return_value=True), \
             patch.object(s.r2_bridge, "enabled", return_value=True), \
             patch.object(s.r2_bridge, "metadata", return_value=None), \
             patch.object(s.r2_bridge, "write_pdf", return_value={}) as upload, \
             patch.object(s.pdf_intelligence, "learn_from_confirmed") as learn:
            saved = s.create_account_from_preview(dict(fields, ticket=preview["ticket"]))
            upload.assert_called_once_with(saved["id"], raw)
            learn.assert_not_called()
        self.assertTrue(saved["learning"]["queued"])
        self.assertTrue((s._learning_dir() / (saved["learning"]["job_id"] + ".json")).exists())
        with s.connection() as conn:
            self.assertEqual(Path(s.account(conn, saved["id"])["pdf_conta"]).read_bytes(), raw)
        with self.assertRaises(ValueError):
            flow.take_preview(preview["ticket"])

    def test_restore_legacy_staff_discount_is_idempotent_and_refuses_paid(self):
        first = s.create_account({
            "fornecedor":"FUNCIONARIO TESTE", "valor":2215.50,
            "vencimento":"2026-11-30","holerite":"sim",
            "funcionario_nome":"Pessoa Teste","pix_padrao":"teste@exemplo.com",
            "competencia":"2026-11"})
        with s.connection() as conn:
            eid=s.holerites.linked_one(conn,first)["funcionario_id"]
        data={"id":first,"employee_id":eid,"operation":"c"*32,
              "before":"2215.50","after":"3215.50","sent":False}
        self.assertTrue(s.restore_legacy_staff_discount(data)["restored"])
        self.assertTrue(s.restore_legacy_staff_discount(data)["restored"])
        with s.connection() as conn:
            self.assertEqual(s.account(conn,first)["valor"],3215.50)
            self.assertFalse(s.account(conn,first)["enviado_pagamento_em"])
        s.register_payment(first,{"data_pagamento":"2026-11-30"})
        with self.assertRaises(ValueError):
            s.restore_legacy_staff_discount({**data,"operation":"d"*32,"before":"3215.50","after":"4215.50"})
        with s.connection() as conn:
            self.assertEqual(s.account(conn,first)["valor"],3215.50)

    def test_staff_manual_credit_is_not_payroll_and_cannot_duplicate(self):
        with s.connection(write=True) as conn:
            s.holerites.bootstrap(conn)
            eid=s.holerites.save_employee(conn,{"nome":"Pessoa Avulsa","chave_pix":"teste@exemplo.com"})
        data={"operation":"f"*32,"employee_id":eid,"amount":"2000.00","due":"2026-11-30"}
        aid=s.create_staff_manual_credit(data)["id"]
        self.assertEqual(s.create_staff_manual_credit(data)["id"],aid)
        with self.assertRaises(ValueError):
            s.create_staff_manual_credit({**data,"operation":"e"*32})
        with s.connection() as conn:
            self.assertEqual(s.account(conn,aid)["valor"],2000)
            self.assertIsNone(s.holerites.linked_one(conn,aid))
        s.staff_payment_send({"operation":"f"*32,"accounts":[{"id":aid,"before":"2000.00","after":"1500.00","already_sent":False}]})
        s.register_payment(aid,{"data_pagamento":"2026-11-30"})
        with s.connection() as conn:
            self.assertEqual(conn.execute("SELECT valor_pago FROM pagamentos WHERE conta_id=?",(aid,)).fetchone()[0],1500)
        s.create_account({"fornecedor":"Pessoa Avulsa","valor":1000,"vencimento":"2026-12-31","holerite":"sim","funcionario_id":eid,"competencia":"2026-12"})
        with self.assertRaises(ValueError):
            s.create_staff_manual_credit({**data,"operation":"d"*32})

    def test_staff_payment_send_atomic_idempotent_and_shared_paid_state(self):
        first = s.create_account({"fornecedor":"FUNCIONARIO TESTE","valor":2000,"vencimento":"2026-11-30"})
        second = s.create_account({"fornecedor":"FUNCIONARIO TESTE","valor":500,"vencimento":"2026-11-30"})
        plan = {"operation":"a"*32,"accounts":[
            {"id":first,"before":"2000.00","after":"1500.00"},
            {"id":second,"before":"500.00","after":"400.00"}]}
        stale = {"operation":"b"*32,"accounts":[plan["accounts"][0],{**plan["accounts"][1],"before":"501.00"}]}
        with self.assertRaises(ValueError):
            s.staff_payment_send(stale)
        with s.connection() as conn:
            self.assertEqual(s.account(conn,first)["valor"],2000)
            self.assertFalse(s.account(conn,first)["enviado_pagamento_em"])
        with s.connection(write=True) as conn:
            conn.execute("UPDATE contas SET enviado_pagamento_em=? WHERE id=?", ("2026-11-29T10:00:00",first))
        with self.assertRaises(ValueError):
            s.staff_payment_send(plan)
        plan["accounts"][0]["already_sent"]=True
        self.assertTrue(s.staff_payment_send(plan)["sent"])
        self.assertTrue(s.staff_payment_send(plan)["sent"])
        with s.connection() as conn:
            self.assertEqual(s.account(conn,first)["enviado_pagamento_em"],"2026-11-29T10:00:00")
        with s.connection() as conn:
            self.assertEqual(s.account(conn,first)["valor"],1500)
            self.assertEqual(s.account(conn,second)["valor"],400)
            self.assertTrue(s.account(conn,first)["enviado_pagamento_em"])
        result=s.batch_pay({"ids":[first,second],"data_pagamento":"2026-11-30"})
        self.assertEqual(result["paid"],[first,second])
        with s.connection() as conn:
            self.assertEqual(sum(row[0] for row in conn.execute("SELECT valor_pago FROM pagamentos WHERE conta_id IN (?,?)",(first,second))),1900)
        self.assertEqual(s.batch_pay({"ids":[first,second],"data_pagamento":"2026-11-30"})["paid"],[])

    def test_layout_learning_queue_preserves_example_without_blocking(self):
        original = self.root / "confirmed.pdf"
        original.write_bytes(b"%PDF-1.4\nexample")
        final = {"fornecedor": "EXEMPLO", "valor": 123.45}
        with patch.object(s.pdf_intelligence, "learn_from_confirmed") as train:
            job = s._enqueue_layout_learning(1, original, final, {})
            train.assert_not_called()
        self.assertTrue(job["queued"])
        pending = s._learning_dir() / (job["job_id"] + ".json")
        snapshot = pending.with_suffix(".pdf")
        self.assertEqual(snapshot.read_bytes(), original.read_bytes())
        original.unlink()
        with patch.object(s, "_learn_reviewed_pdf",
                          return_value=({"verified_fields": ["recebedor"]}, "")) as train:
            s._run_learning_job(pending)
            train.assert_called_once_with(snapshot, final, {})
        self.assertFalse(pending.exists())
        self.assertFalse(snapshot.exists())

    def test_layout_learning_failure_keeps_confirmed_example(self):
        original = self.root / "confirmed.pdf"
        original.write_bytes(b"%PDF-1.4\nexample")
        job = s._enqueue_layout_learning(1, original, {"valor": 100}, {})
        pending = s._learning_dir() / (job["job_id"] + ".json")
        with patch.object(s, "_learn_reviewed_pdf", return_value=({}, "Não aprendido")):
            s._run_learning_job(pending)
        self.assertTrue(pending.with_suffix(".failed").exists())
        self.assertTrue(pending.with_suffix(".pdf").exists())

    def test_accounts_r2_unavailable_does_not_repeat_remote_request(self):
        s.create_account({"fornecedor": "EXEMPLO", "valor": 20,
                          "vencimento": "2026-11-30"})
        with patch.object(s.r2_bridge, "existing_ids",
                          side_effect=s.r2_bridge.R2Unavailable("offline")) as listing:
            result = s.list_accounts()
        self.assertEqual(len(result["accounts"]), 2)
        listing.assert_called_once()
        self.assertTrue(all(not row["has_pdf"] for row in result["accounts"]))

    def test_excel_export_download_has_session_and_does_not_change_accounts(self):
        httpd = s.LocalServer(("127.0.0.1", 0), s.Handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (httpd.shutdown(), httpd.server_close(), thread.join(2)))
        endpoint = f"http://127.0.0.1:{httpd.server_port}/api/export/excel"
        payload = json.dumps({"ids": [1], "label": "Em aberto | Teste"}).encode()
        headers = {"Content-Type": "application/json", "X-Local-Token": s.TOKEN}
        before = s.list_accounts()["accounts"][0].copy()
        with patch.object(s.r2_bridge,"existing_ids",side_effect=AssertionError("Exportação não deve consultar R2")):
            with urlopen(Request(endpoint, data=payload, method="POST",
                                 headers=headers), timeout=15) as response:
                self.assertEqual(response.status, 200)
                self.assertIn("spreadsheetml.sheet", response.headers["Content-Type"])
                self.assertIn(".xlsx", response.headers["Content-Disposition"])
                raw = response.read()
        with ZipFile(BytesIO(raw)) as archive:
            sheet = archive.read("xl/worksheets/sheet1.xml")
            self.assertIn(b"PROVA SEM PDF", sheet)
            self.assertIn(b'autoFilter ref="A1:F2"', sheet)
            self.assertIn(b"123.45", sheet)
        self.assertEqual(s.list_accounts()["accounts"][0], before)
        with self.assertRaises(HTTPError) as unauthorized:
            urlopen(Request(endpoint, data=payload, method="POST",
                            headers={"Content-Type": "application/json"}), timeout=15)
        self.assertEqual(unauthorized.exception.code, 403)
        unauthorized.exception.close()
        missing_id = json.dumps({"ids": [9999]}).encode()
        with self.assertRaises(HTTPError) as stale:
            urlopen(Request(endpoint, data=missing_id, method="POST",
                            headers=headers), timeout=15)
        self.assertEqual(stale.exception.code, 409)
        stale.exception.close()

    def test_contas4_importar_holerite_novo_cadastra_funcionario_e_pix_juntos(self):
        from portable_app import pdf_workflows as flow
        import fitz
        flow.PREVIEWS.clear()
        self.addCleanup(flow.PREVIEWS.clear)
        with fitz.open() as doc:
            page = doc.new_page()
            page.insert_text((45, 65), "RECIBO DE PAGAMENTO DE SALARIO")
            page.insert_text((45, 85), "FUNCIONARIO: MARIA JOSE DE SOUZA")
            page.insert_text((45, 105), "COMPETENCIA: 11/2026")
            raw = doc.tobytes()
        preview = flow.preview(
            raw, "Holerite novembro 2026.pdf", self.root,
            lambda path: {"fields": {
                "fornecedor": "FAZENDA NOVO HORIZONTE",
                "valor": 3200.00, "vencimento": "2026-12-05"
            }},
        )
        file_path, _, _ = flow.take_preview(preview["ticket"])
        guess = s.holerites.detect_from_document(
            preview["original_filename"], file_path, preview.get("fields")
        )
        self.assertTrue(guess["detected"])
        self.assertEqual(guess["funcionario_sugestao"], "MARIA JOSE DE SOUZA")
        self.assertEqual(guess["competencia_sugestao"], "2026-11")
        with s.connection() as conn:
            self.assertFalse(s.holerites.tables_exist(conn))
        # Confirmar as duas etapas do formulário (Pix + dados da conta).
        with patch.object(s.pdf_intelligence, "learn_from_confirmed", return_value={}):
            saved = s.create_account_from_preview({
                "ticket": preview["ticket"],
                "fornecedor": guess["funcionario_sugestao"],
                "valor": 3200.00, "vencimento": "2026-12-05",
                "observacoes": "HOLERITE NOVEMBRO 2026.pdf",
                "holerite": "sim",
                "funcionario_nome": guess["funcionario_sugestao"],
                "pix_padrao": "maria@exemplo.com",
                "competencia": guess["competencia_sugestao"],
            })
        with s.connection() as conn:
            employees = s.holerites.get_employees(conn)
            self.assertEqual(len(employees), 1)
            self.assertEqual(employees[0]["chave_pix"], "maria@exemplo.com")
        rows = {entry["id"]: entry for entry in s.list_accounts()["accounts"]}
        self.assertTrue(rows[saved["id"]]["holerite"])
        self.assertEqual(rows[saved["id"]]["competencia"], "2026-11")
        self.assertIn("maria@exemplo.com", s.prepare_send(saved["id"])["text"])
        with s.connection() as conn:
            pdf = s.account(conn, saved["id"])["pdf_conta"]
        self.assertTrue(Path(pdf).is_file())
        with fitz.open(pdf) as doc:
            self.assertEqual(doc.page_count, 1)

    def test_contas4_windows_manifest_retroativo_inclui_pagos(self):
        pdf = self._real_pdf("PDF RETROATIVO")
        s.upload_pdf(1, pdf, "vencimento.pdf")
        s.register_payment(1, {"data_pagamento": date.today().isoformat()})
        httpd = s.LocalServer(("127.0.0.1", 0), s.Handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(
            lambda: (httpd.shutdown(), httpd.server_close(), thread.join(2))
        )
        url = f"http://127.0.0.1:{httpd.server_port}/api/windows/pdf-manifest"
        with self.assertRaises(HTTPError) as forbidden:
            urlopen(url, timeout=5)
        self.assertEqual(forbidden.exception.code, 403)
        forbidden.exception.close()
        with patch.object(s.r2_bridge, "enabled", return_value=False):
            request = Request(url, headers={"X-Local-Token": s.TOKEN})
            with urlopen(request, timeout=6) as response:
                listing = json.load(response)
        self.assertTrue(listing["ok"])
        entry = next(item for item in listing["items"] if item["id"] == 1)
        self.assertRegex(entry["sha256"], r"^[a-f0-9]{64}$")
        self.assertEqual(entry["size"], len(pdf))
        self.assertEqual(entry["vencimento"], date.today().isoformat())

    def test_contas4_pdf_pago_recupera_do_r2_sem_arquivo_local(self):
        pdf = self._real_pdf("PDF PAGO R2")
        s.upload_pdf(1, pdf, "doc.pdf")
        local = s.pdf_path(1)
        s.register_payment(1, {"data_pagamento": date.today().isoformat()})
        local.rename(local.with_suffix(".pdf.hidden"))
        httpd = s.LocalServer(("127.0.0.1", 0), s.Handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(
            lambda: (httpd.shutdown(), httpd.server_close(), thread.join(2))
        )
        url = f"http://127.0.0.1:{httpd.server_port}/api/accounts/1/pdf"
        with patch.object(s.r2_bridge, "read_pdf", return_value=pdf) as remote:
            request = Request(url, headers={"X-Local-Token": s.TOKEN})
            with urlopen(request, timeout=6) as response:
                received = response.read()
            remote.assert_called_once_with(1)
        self.assertEqual(received, pdf)

    def test_contas4_pdf_upload_also_writes_r2_automatically(self):
        data = self._real_pdf("ARQUIVO SIMULTANEO R2 E WINDOWS")
        with patch.object(s.r2_bridge, "enabled", return_value=True), \
             patch.object(s.r2_bridge, "available", return_value=False), \
             patch.object(s.r2_bridge, "metadata", return_value=None), \
             patch.object(s.r2_bridge, "write_pdf", return_value={}) as uploaded:
            saved = s.upload_pdf(1, data, "holerite.pdf")
            uploaded.assert_called_once_with(1, data)
        self.assertTrue(Path(saved["folder"], saved["name"]).is_file())
        with s.connection() as conn:
            self.assertEqual(
                Path(s.account(conn, 1)["pdf_conta"]).read_bytes(), data
            )

    def test_contas4_pdf_upload_r2_failure_preserves_existing_database(self):
        data = self._real_pdf("ARQUIVO COM ERRO R2")
        with s.connection() as conn:
            before = s.account(conn, 1)["pdf_conta"]
        with patch.object(s.r2_bridge, "enabled", return_value=True), \
             patch.object(s.r2_bridge, "available", return_value=False), \
             patch.object(s.r2_bridge, "metadata", return_value=None), \
             patch.object(s.r2_bridge, "write_pdf",
                          side_effect=s.r2_bridge.R2Unavailable("R2 indisponível")):
            with self.assertRaisesRegex(s.r2_bridge.R2Unavailable, "R2 indisponível"):
                s.upload_pdf(1, data, "falha-r2.pdf")
        with s.connection() as conn:
            self.assertEqual(s.account(conn, 1)["pdf_conta"], before)

    def test_contas4_pagamento_mesclado_enviado_ao_r2(self):
        import fitz
        s.upload_pdf(1, self._real_pdf("BOLETO ORIGINAL"), "boleto.pdf")
        proof = self._real_pdf("COMPROVANTE BANCARIO")
        with patch.object(s.r2_bridge, "enabled", return_value=True), \
             patch.object(s.r2_bridge, "available", return_value=False), \
             patch.object(s.r2_bridge, "write_pdf", return_value={}) as uploaded:
            paid = s.register_payment_with_receipt(
                1, date.today().isoformat(), proof, manual_confirmed=True
            )
            uploaded.assert_called_once()
        self.assertTrue(paid["merged"])
        r2_args = uploaded.call_args.args
        self.assertEqual(r2_args[0], 1)
        with fitz.open(stream=r2_args[1], filetype="pdf") as doc:
            self.assertEqual(doc.page_count, 2)
        with s.connection() as conn:
            self.assertEqual(
                Path(s.account(conn, 1)["pdf_conta"]).read_bytes(), r2_args[1]
            )

    def test_contas4_holerite_pix_reused_in_next_month_without_overwriting_account(self):
        first = s.create_account({
            "fornecedor": "FAZENDA NOVO HORIZONTE",
            "valor": 3100.00, "vencimento": "2026-11-05",
            "observacoes": "HOLERITE DE OUTUBRO",
            "holerite": "sim", "funcionario_nome": "João da Silva",
            "pix_padrao": "joao@exemplo.com", "competencia": "2026-10",
        })
        rows = {r["id"]: r for r in s.list_accounts()["accounts"]}
        self.assertTrue(rows[first]["holerite"])
        self.assertEqual(rows[first]["competencia"], "2026-10")
        self.assertEqual(rows[first]["pix_padrao"], "joao@exemplo.com")
        self.assertEqual(rows[first]["funcionario_nome"], "João da Silva")
        self.assertIn("RECEBEDOR: João da Silva", s.prepare_send(first)["text"])
        self.assertIn("joao@exemplo.com", s.prepare_send(first)["text"])
        with s.connection() as conn:
            self.assertEqual(s.account(conn, first)["codigo_pagamento"], "")
            eid = s.holerites.get_employees(conn)[0]["id"]

        second = s.create_account({
            "fornecedor": "FAZENDA NOVO HORIZONTE",
            "valor": 3250.00, "vencimento": "2026-12-05",
            "observacoes": "HOLERITE NOVEMBRO",
            "holerite": "sim", "funcionario_id": eid, "competencia": "2026-11",
        })
        rows = {r["id"]: r for r in s.list_accounts()["accounts"]}
        self.assertEqual(rows[second]["pix_padrao"], "joao@exemplo.com")
        self.assertNotEqual(rows[first]["valor"], rows[second]["valor"])
        self.assertIn("R$ 3.250,00", s.prepare_send(second)["text"])
        with s.connection(write=True) as conn:
            s.holerites.save_employee(conn, {
                "id": eid, "nome": "João da Silva",
                "chave_pix": "11999990000"
            })
        self.assertIn("11999990000", s.prepare_send(second)["text"])
        self.assertNotIn("joao@exemplo.com", s.prepare_send(second)["text"])

        # Pagamentos passam pelo motor original; não são duplicados.
        s.register_payment(second, {"data_pagamento": date.today().isoformat()})
        rows = {r["id"]: r for r in s.list_accounts()["accounts"]}
        self.assertEqual(rows[second]["status"], "Paga")
        with self.assertRaises(ValueError):
            s.register_payment(second, {"data_pagamento": date.today().isoformat()})

    def test_contas4_holerite_sem_pix_nao_cadastra_funcionario_nem_conta(self):
        before = s.list_accounts()["count"]
        with self.assertRaisesRegex(ValueError, "chave Pix"):
            s.create_account({
                "fornecedor": "MARCOS PEREIRA",
                "valor": 1800.00, "vencimento": "2026-12-05",
                "holerite": "sim", "funcionario_nome": "MARCOS PEREIRA",
                "pix_padrao": "", "competencia": "2026-11",
                "observacoes": "HOLERITE NOVEMBRO"
            })
        self.assertEqual(s.list_accounts()["count"], before)
        with s.connection() as conn:
            self.assertFalse(s.holerites.tables_exist(conn))

    def test_contas4_holerite_new_employee_rolls_back_on_invalid_competencia(self):
        with self.assertRaisesRegex(ValueError, "Competência"):
            s.create_account({
                "fornecedor": "FNH", "valor": 1300,
                "vencimento": "2026-12-05", "holerite": "sim",
                "funcionario_nome": "Maria Pessoa",
                "competencia": "2026-13", "pix_padrao": "12345678900"
            })
        self.assertEqual(s.list_accounts()["count"], 1)
        with s.connection() as conn:
            self.assertFalse(s.holerites.tables_exist(conn))

    def test_contas4_holerite_http_registry_requires_token(self):
        httpd = s.LocalServer(("127.0.0.1", 0), s.Handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (httpd.shutdown(), httpd.server_close(), thread.join(2)))
        address = f"http://127.0.0.1:{httpd.server_port}/api/holerites"
        with self.assertRaises(HTTPError) as unauthorized:
            urlopen(address, timeout=5)
        self.assertEqual(unauthorized.exception.code, 403)
        unauthorized.exception.close()
        with urlopen(Request(address, headers={"X-Local-Token": s.TOKEN}),
                     timeout=5) as response:
            registry = json.load(response)
        self.assertEqual(registry["funcionarios"], [])
        self.assertEqual(s.list_accounts()["count"], 1)

    def test_due_today_is_overdue_in_server_and_account_summary(self):
        today = date.today()
        self.assertEqual(s.status(today.isoformat(), None), "Vencida")
        self.assertEqual(s.status((today - timedelta(days=1)).isoformat(), None), "Vencida")
        self.assertEqual(s.status((today + timedelta(days=1)).isoformat(), None), "Próxima")
        self.assertEqual(s.status((today + timedelta(days=5)).isoformat(), None), "Próxima")
        self.assertEqual(s.status((today + timedelta(days=6)).isoformat(), None), "Em dia")
        self.assertEqual(s.status(today.isoformat(), today.isoformat()), "Paga")
        # A linha no SQLite é um lançamento real de teste que vence hoje.
        record = s.list_accounts()["accounts"][0]
        self.assertEqual(record["status"], "Vencida")
        self.assertEqual(record["vencimento"], today.isoformat())

    def test_read_uses_same_database_and_never_requires_pdf(self):
        state = s.list_accounts()
        self.assertEqual(len(state["accounts"]), 1)
        account = state["accounts"][0]
        self.assertEqual(account["fornecedor"], "PROVA SEM PDF")
        self.assertFalse(account["has_pdf"])
        self.assertNotEqual(account["status"], "Paga")

    def test_payment_text_uses_requested_order_and_blank_line_before_pix(self):
        pix = ("00020101021226900014br.gov.bcb.pix2568qrcodepix.bb.com.br/"
               "pix/v2/cobv/78def1eb-2249-49b6-9f9c-7b7205947d79")
        data = {
            "fornecedor": "RECEITA FEDERAL",
            "documento": "00000000000100",
            "pagador": "JONAS NELMAR MARLOW",
            "referencia": "ITR",
            "valor": 270.35,
            "vencimento": "2026-10-09",
            "tipo_pagamento": "PIX",
            "codigo_pagamento": pix,
            "observacoes": "ITR CIB 9463750-4.pdf",
        }
        expected = (
            "RECEBEDOR: RECEITA FEDERAL\n\n"
            "VALOR: R$ 270,35\n\n"
            "ITR CIB 9463750-4\n\n" + pix
        )
        self.assertEqual(s.payment_text(data), expected)
        # O texto copiado nao altera observacoes armazenadas.
        self.assertEqual(data["observacoes"], "ITR CIB 9463750-4.pdf")
        # Sem codigo, termina na observacao sem linhas em branco extras.
        data["codigo_pagamento"] = ""
        self.assertEqual(s.payment_text(data), expected.rsplit("\n\n", 1)[0])
        # Extensao PDF em caixa alta e espacos extras tambem devem sair.
        data["observacoes"] = " SEGURO ULTIMA PARCELA CAR 3.PDF  "
        self.assertEqual(
            s.payment_text(data),
            "RECEBEDOR: RECEITA FEDERAL\n\nVALOR: R$ 270,35"
            "\n\nSEGURO ULTIMA PARCELA CAR 3",
        )
        # Sem observacao nao gerar uma secao vazia.
        data["observacoes"] = ""
        self.assertEqual(
            s.payment_text(data),
            "RECEBEDOR: RECEITA FEDERAL\n\nVALOR: R$ 270,35",
        )

    def test_staff_send_before_history_update_recovers_actual_send(self):
        from datetime import datetime, timezone
        old=(datetime.now()-timedelta(days=12)).isoformat(timespec="seconds")
        recent=datetime.now(timezone.utc).replace(microsecond=0)
        with s.connection(write=True) as conn:
            conn.execute("UPDATE contas SET enviado_pagamento_em=? WHERE id=1",(old,))
            conn.execute("""CREATE TABLE staff_payment_operations(
                operation TEXT PRIMARY KEY, signature TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
            conn.execute("INSERT INTO staff_payment_operations VALUES(?,?,?)",
                ("a"*32,json.dumps([[1,"123.45","123.45",True]]),recent.strftime("%Y-%m-%d %H:%M:%S")))
            conn.execute("INSERT INTO staff_payment_operations VALUES(?,?,?)",
                ("b"*32,json.dumps(["legacy-release",1,1,"123.45","133.45",False]),
                 (recent+timedelta(seconds=10)).strftime("%Y-%m-%d %H:%M:%S")))
        row=s.list_accounts()["accounts"][0]
        self.assertEqual(row["last_sent_at"],recent.isoformat())
        self.assertLess(row["send_age_seconds"],60)
        self.assertEqual(row["enviado_pagamento_em"],old)
        with s.connection(write=True) as conn:
            s.ensure_send_history(conn)
            conn.execute("INSERT INTO account_send_history(account_id,sent_at,origin) VALUES(1,?,'staff')",
                (recent.astimezone().replace(tzinfo=None).isoformat(),))
        with s.connection() as conn:
            events=s.send_history(conn,1)["events"]
            self.assertEqual([e["origin"] for e in events],["staff","legacy"])
            self.assertEqual(events[0]["sent_at"],recent.isoformat())
        s.register_payment(1,{"data_pagamento":date.today().isoformat()})
        self.assertIsNone(s.list_accounts()["accounts"][0]["send_age_seconds"])

    def test_send_history_tracks_resend_batch_and_paid_state(self):
        old="2026-11-20T09:00:00"
        with s.connection(write=True) as conn:
            conn.execute("UPDATE contas SET enviado_pagamento_em=? WHERE id=1",(old,))
        with s.connection() as conn:
            self.assertEqual(s.send_history(conn,1)["events"],[{"sent_at":old,"origin":"legacy"}])
        ready=s.prepare_send(1)
        with patch.object(s,"stamp",return_value="2026-11-25T10:00:00"):
            s.confirm_send(1,ready["nonce"])
        batch=s.prepare_batch_send({"ids":[1]})
        with patch.object(s,"stamp",return_value="2026-11-26T10:00:00"):
            s.confirm_batch_send({"nonce":batch["nonce"]})
        with s.connection() as conn:
            events=s.send_history(conn,1)["events"]
            self.assertEqual([e["origin"] for e in events],["batch","individual","legacy"])
            self.assertEqual(s.account(conn,1)["enviado_pagamento_em"],old)
        row=s.list_accounts()["accounts"][0]
        self.assertEqual(row["last_sent_at"],"2026-11-26T10:00:00")
        self.assertTrue(row["has_send_history"])
        s.register_payment(1,{"data_pagamento":date.today().isoformat()})
        row=s.list_accounts()["accounts"][0]
        self.assertEqual(row["status"],"Paga")
        self.assertIsNone(row["send_age_seconds"])
        with self.assertRaises(ValueError):
            s.confirm_send(1,s.prepare_send(1)["nonce"])
        with s.connection() as conn:
            self.assertEqual(len(s.send_history(conn,1)["events"]),3)

    def test_send_is_not_persisted_until_acknowledgment(self):
        ready = s.prepare_send(1)
        self.assertIn("VALOR: R$ 123,45", ready["text"])
        with closing(sqlite3.connect(self.db)) as conn:
            before = conn.execute(
                "SELECT enviado_pagamento_em FROM contas WHERE id=1").fetchone()
        self.assertEqual(before[0], "")
        with self.assertRaises(ValueError):
            s.confirm_send(1, "invalid nonce")
        date_sent = s.confirm_send(1, ready["nonce"])
        self.assertTrue(date_sent)
        # O nonce é de uso único, não permite marcar várias contas de uma vez.
        with self.assertRaises(ValueError):
            s.confirm_send(1, ready["nonce"])
        other = s.prepare_send(1)
        self.assertEqual(s.confirm_send(1, other["nonce"]), date_sent)
        self.assertEqual(len(list((self.root / "backups").glob("*.db"))), 1)

    def test_account_edit_does_not_touch_pdf_or_sent_status(self):
        s.confirm_send(1, s.prepare_send(1)["nonce"])
        with closing(sqlite3.connect(self.db)) as conn:
            before = conn.execute(
                "SELECT enviado_pagamento_em FROM contas WHERE id=1").fetchone()[0]
        s.edit_account(1, {
            "fornecedor": "EDITADA", "valor": 139.20, "vencimento": "2026-12-30",
            "observacoes": "Editada sem sobrescrever movimento"
        })
        after = s.list_accounts()["accounts"][0]
        self.assertEqual(after["fornecedor"], "EDITADA")
        self.assertEqual(after["enviado_pagamento_em"], before)

    def test_payment_without_receipt_and_duplicate_block(self):
        s.register_payment(1, {"data_pagamento": date.today().isoformat()})
        self.assertEqual(s.list_accounts()["accounts"][0]["status"], "Paga")
        with self.assertRaises(ValueError):
            s.register_payment(1, {"data_pagamento": date.today().isoformat()})
        with self.assertRaises(ValueError):
            s.remove_account(1)

    def test_tags_feature_hidden_without_deleting_legacy_tables(self):
        with closing(sqlite3.connect(self.db)) as conn:
            conn.executescript(
                "CREATE TABLE cc_tags(id INTEGER PRIMARY KEY,name TEXT);"
                "CREATE TABLE cc_account_tags(account_id INTEGER,tag_id INTEGER);"
                "INSERT INTO cc_tags VALUES(1,'ANTIGA');"
                "INSERT INTO cc_account_tags VALUES(1,1);"
            )
            conn.commit()
        state = s.list_accounts()
        self.assertNotIn("tags", state)
        self.assertNotIn("tags", state["accounts"][0])
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT name FROM cc_tags WHERE id=1").fetchone()[0], "ANTIGA")


    def test_manual_edit_of_existing_pdf_trains_corrected_field(self):
        """A correção FEITA DEPOIS do cadastro também ensina o OCR."""
        bill = self._real_pdf("BOLETO PARA CORRECAO")
        s.upload_pdf(1, bill, "CONTA TESTE.pdf")
        with patch.object(s.pdf_intelligence, "learn_from_confirmed", return_value={
            "learned": True, "fields": ["recebedor"], "corrected_fields": ["recebedor"],
        }) as train:
            saved = s.edit_account(1, {
                "fornecedor": "FORNECEDOR CORRIGIDO", "valor": 123.45,
                "vencimento": date.today().isoformat(),
                "observacoes": "Teste de cadastro",
            })
        self.assertFalse(saved["warning"])
        self.assertTrue(train.called)
        self.assertEqual(train.call_args.args[1]["fornecedor"], "FORNECEDOR CORRIGIDO")
        self.assertEqual(s.list_accounts()["accounts"][0]["fornecedor"], "FORNECEDOR CORRIGIDO")

    def test_failed_ocr_learning_does_not_lose_manual_correction(self):
        """Feedback transparente: edicao salva mesmo se aprendizado falhar."""
        bill = self._real_pdf("BOLETO PARA CORRECAO")
        s.upload_pdf(1, bill, "CONTA TESTE.pdf")
        with patch.object(s.pdf_intelligence, "learn_from_confirmed", return_value={
            "learned": True, "fields": ["valor"], "corrected_fields": [],
        }):
            saved = s.edit_account(1, {
                "fornecedor": "NOME CORRIGIDO", "valor": 123.45,
                "vencimento": date.today().isoformat(),
            })
        self.assertIn("não foi aprendida", saved["warning"])
        self.assertEqual(s.list_accounts()["accounts"][0]["fornecedor"], "NOME CORRIGIDO")

    def test_learning_must_reapply_correction_before_claiming_success(self):
        """Localizar no treinamento nao basta: leitura apos treinamento deve bater."""
        bill = self._real_pdf("BOLETO")
        s.upload_pdf(1, bill, "BOLETO.pdf")
        with patch.object(s.pdf_intelligence, "learn_from_confirmed", return_value={
            "learned": True, "fields": ["recebedor"],
            "corrected_fields": ["recebedor"], "verified_fields": [],
        }):
            result = s.edit_account(1, {
                "fornecedor": "NOME CONFERIDO", "valor": 123.45,
                "vencimento": date.today().isoformat(),
            })
        self.assertIn("não foi aprendida", result["warning"])
        self.assertEqual(s.list_accounts()["accounts"][0]["fornecedor"], "NOME CONFERIDO")

    def test_existing_pdf_without_changes_is_not_retrained(self):
        bill = self._real_pdf("BOLETO")
        s.upload_pdf(1, bill, "CONTA TESTE.pdf")
        with patch.object(s.pdf_intelligence, "learn_from_confirmed") as train:
            result = s.edit_account(1, {
                "fornecedor": "PROVA SEM PDF", "valor": 123.45,
                "vencimento": date.today().isoformat(),
                "observacoes": "Observação alterada; não é campo OCR",
            })
        self.assertEqual(result["warning"], "")
        train.assert_not_called()

    def test_attach_pdf_and_do_not_delete_physical_document(self):
        result = s.upload_pdf(1, self._real_pdf("NOTA FISCAL"), "nota fiscal.pdf")
        self.assertTrue(result["name"].endswith(".pdf"))
        self.assertFalse(result["organized"])  # sem pasta-base configurada
        saved = s.pdf_path(1)
        self.assertTrue(saved.exists())
        self.assertEqual(saved.parent, self.root / "documents" / "portatil")
        s.remove_account(1)
        self.assertTrue(saved.exists())  # nunca apagar documentos ao excluir cadastro

    def test_imported_pdf_uses_existing_year_month_structure(self):
        """Mesmo destino definido no app legado: BOLETOS ano / mês."""
        base = self.root / "MINHA PASTA DE BOLETOS"
        base.mkdir()
        (self.root / "config_documentos.json").write_text(
            json.dumps({"pasta_base": str(base)}, ensure_ascii=False),
            encoding="utf-8"
        )
        s.edit_account(1, {
            "fornecedor": "FORNECEDOR/TESTE", "valor": 123.45,
            "vencimento": "2026-10-15", "observacoes": "BOLETO FATURA TESTE.pdf"
        })
        first_pdf = self._real_pdf("PRIMEIRA FATURA")
        second_pdf = self._real_pdf("SEGUNDA FATURA")
        result = s.upload_pdf(1, first_pdf, "qualquer.pdf")
        target = s.pdf_path(1)
        self.assertTrue(result["organized"])
        self.assertEqual(
            target.parent, base / "BOLETOS 2026" / "10 - OUTUBRO"
        )
        self.assertEqual(target.name, "BOLETO FATURA TESTE.pdf")
        self.assertEqual(target.read_bytes(), first_pdf)
        repeated = s.upload_pdf(1, second_pdf, "qualquer.pdf")
        other = s.pdf_path(1)
        self.assertEqual(other.name, "BOLETO FATURA TESTE (1).pdf")
        self.assertNotEqual(target, other)
        self.assertEqual(target.read_bytes(), first_pdf)
        self.assertEqual(other.read_bytes(), second_pdf)
        self.assertTrue(repeated["organized"])
        self.assertEqual(len(list((self.root / "backups").glob("*.db"))), 1)

    def test_configured_base_already_boletos_year_is_normalized(self):
        base = self.root / "ARQUIVOS"
        (base / "BOLETOS 2026").mkdir(parents=True)
        (self.root / "config_documentos.json").write_text(
            json.dumps({"pasta_base": str(base / "BOLETOS 2026")}),
            encoding="utf-8"
        )
        self.assertEqual(s._pasta_documentos_configurada(), base)

    def test_cannot_write_to_missing_database(self):
        with patch.object(s, "DB_PATH", self.root / "not_exists.db"):
            with self.assertRaises(FileNotFoundError):
                s.create_account({
                    "fornecedor": "FAKE", "valor": 100, "vencimento": "2026-12-30"
                })
            self.assertFalse((self.root / "not_exists.db").exists())

    def test_portable_list_has_no_actions_column_and_popup_on_double_click(self):
        html = (s.WEB_DIR / "index.html").read_text(encoding="utf-8")
        js = (s.WEB_DIR / "app.js").read_text(encoding="utf-8")
        self.assertNotIn("<th>Ações</th>", html)
        self.assertIn('id="menu"', html)
        self.assertIn('data-action="send"', html)
        self.assertIn("addEventListener('dblclick'", js)
        self.assertIn("/icons/sent.svg", html)
        self.assertIn("window.__CONTAS_TOKEN__", js)
        self.assertIn("/api/import/preview", js)
        self.assertIn("preview.original_filename", js)
        self.assertIn("notice(saved.warning,true,10000)", js)
        self.assertIn("**edit_account(account_id, data)", (s.ROOT / "portable_app" / "server.py").read_text(encoding="utf-8"))
        self.assertNotIn('id="ocrMode"', html)
        self.assertNotIn('value="legacy"', html)
        self.assertIn("'X-Ocr-Mode':'hybrid'", js)
        self.assertIn('id="dropZone"', html)
        self.assertIn("document.addEventListener('drop'", js)
        self.assertIn("importNewPDF(files[0])", js)
        self.assertIn('data-label="Valor"', js)
        self.assertIn("@media(max-width:990px)", html)
        self.assertIn('rel="icon"', html)
        self.assertTrue((s.ROOT / "tools" / "CREATE_WEB_ICON.ps1").is_file())
        self.assertTrue((s.ROOT / "tools" / "RETIRE_INSTALLED_DESKTOP.ps1").is_file())
        shortcut_script = (s.ROOT / "ABRIR_CONTROLE_DE_CONTAS.vbs").read_text(encoding="utf-8")
        self.assertIn("SET_WEB_AS_PRIMARY.ps1", shortcut_script)
        self.assertIn("If ready Then", shortcut_script)
        self.assertIn("controle_contas_web.ico", (s.ROOT / "tools" / "SET_WEB_AS_PRIMARY.ps1").read_text(encoding="utf-8"))
        self.assertIn("analysis?.ocr_comparison", js)
        self.assertIn("/api/import/commit", js)
        self.assertIn("/pay-with-receipt", js)
        self.assertIn("data-action=\"reanalyze\"", html)
        self.assertIn("data-action=\"copy-code\"", html)
        self.assertIn("data-action=\"cancel-suggestion\"", html)
        self.assertNotIn('id="bulkTags"', html)
        self.assertNotIn('id="tagFilter"', html)
        self.assertNotIn('data-action="tags"', html)
        self.assertNotIn('data-label="TAG"', js)
        self.assertNotIn("/api/batch/tags", js)
        self.assertNotIn('id="bulkBar"', html)
        self.assertNotIn('class="bulk-check"', js)
        self.assertNotIn('id="bulkSuggest"', html)
        self.assertNotIn('id="bulkSend"', html)
        self.assertNotIn('id="bulkPay"', html)
        self.assertNotIn("function checkedIds(", js)
        self.assertNotIn("function payBulk(", js)
        self.assertIn("await copyText(ready.text)", js)
        self.assertIn('id="resetColumns"', html)
        self.assertIn('id="aiConnect"', html)
        self.assertIn("'/api/ai/connect'", js)
        self.assertIn("'/api/ai/status'", js)
        self.assertIn("'/api/ai/consent'", js)
        self.assertIn("'/api/ai/disconnect'", js)
        # GPT somente sob demanda, sem uso em importacao/releitura.
        server_source = (s.ROOT / "portable_app" / "server.py").read_text(encoding="utf-8")
        self.assertNotIn("AI_ASSIST.enhance(", server_source)
        self.assertIn('route == "/api/ai/correct"', server_source)
        self.assertIn("AI_ASSIST.correct(pdf_file, current)", server_source)
        self.assertIn('id="correctGPT"', js)
        self.assertIn("api('/api/ai/correct','POST',request)", js)
        self.assertIn("clique em Salvar para treinar o OCR", js)
        self.assertNotIn("Complementar automaticamente campos vazios", js)
        self.assertIn("Nenhum PDF será enviado automaticamente", js)
        self.assertIn("if(preview?.ticket)activePreviewTicket=preview.ticket", js)
        self.assertIn("initializeColumnResizing()", js)
        self.assertIn("window.localStorage.setItem(COL_KEY", js)
        self.assertIn("Math.max(COL_MIN[i]", js)
        self.assertIn("touch-action:none", html)
        self.assertNotIn('class="footer"', html)
        self.assertNotIn('data-tab="paid"', html)
        self.assertIn('id="paidCard"', html)
        self.assertIn("<small>PAGAS</small>", html)
        self.assertNotIn("PAGAS (ESTE MÊS)", html)
        self.assertIn("totals.Paga[0]++", js)
        self.assertIn("togglePaidView", js)
        self.assertIn("setAccountView('paid')", js)
        self.assertIn("if(!saved&&$('accountForm')&&!window.confirm(", js)
        self.assertIn("if(ticket&&!saved)api('/api/import/cancel'", js)
        self.assertIn("if(ok)closeModal({saved:true})", js)
        self.assertIn("addEventListener('click',()=>closeModal())", js)

    def test_cancelled_ocr_preview_leaves_no_record_or_document(self):
        from portable_app import pdf_workflows as flow
        flow.PREVIEWS.clear()
        self.addCleanup(flow.PREVIEWS.clear)
        data = self._real_pdf("DOCUMENTO CANCELADO")
        staged = flow.preview(
            data, "cancelado.pdf", self.root,
            lambda _: {"fields": {
                "fornecedor": "TESTE", "valor": 100,
                "vencimento": "2026-12-20",
            }},
        )
        temporary, _filename, _predicted = flow.take_preview(staged["ticket"])
        self.assertTrue(temporary.is_file())
        self.assertEqual(s.list_accounts()["count"], 1)
        flow.consume_preview(staged["ticket"])
        self.assertFalse(temporary.exists())
        self.assertEqual(s.list_accounts()["count"], 1)
        with self.assertRaises(ValueError):
            flow.take_preview(staged["ticket"])

    def test_gpt_correction_requires_click_and_does_not_save_preview(self):
        """Botao GPT apenas devolve sugestoes; PDF e banco so mudam ao salvar."""
        from portable_app import pdf_workflows as flow
        baseline = {"fornecedor": "FORNECEDOR ERRADO", "valor": 40.5,
                    "vencimento": "2026-12-21", "pagador": ""}
        preview = flow.preview(self._real_pdf("BOLETO TESTE"),
                               "DOCUMENTO.pdf", self.root,
                               lambda _path: {"fields": baseline.copy()})
        ticket = preview["ticket"]
        self.addCleanup(flow.consume_preview, ticket)
        httpd = s.LocalServer(("127.0.0.1", 0), s.Handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (httpd.shutdown(), httpd.server_close(), thread.join(2)))
        url = "http://127.0.0.1:" + str(httpd.server_port) + "/api/ai/correct"
        payload = json.dumps({"ticket": ticket, "fields": baseline}).encode()
        request = Request(url, data=payload, method="POST", headers={
            "Content-Type": "application/json", "X-Local-Token": s.TOKEN,
        })
        with patch.object(s.AI_ASSIST, "status", return_value={"enabled": False}), \
             patch.object(s.AI_ASSIST, "correct") as correct:
            with self.assertRaises(HTTPError) as refusal:
                urlopen(request, timeout=5)
            self.assertEqual(refusal.exception.code, 409)
            refusal.exception.close()
            correct.assert_not_called()
        suggestions = {"fields": dict(baseline, fornecedor="EMPRESA CORRETA"),
                       "changed": ["fornecedor"]}
        with patch.object(s.AI_ASSIST, "status", return_value={"enabled": True}), \
             patch.object(s.AI_ASSIST, "correct", return_value=suggestions) as correct:
            with urlopen(request, timeout=5) as response:
                result = json.load(response)
            correct.assert_called_once()
        self.assertEqual(result["fields"]["fornecedor"], "EMPRESA CORRETA")
        self.assertEqual(flow.take_preview(ticket)[2], baseline)
        self.assertEqual(s.list_accounts()["count"], 1)
        self.assertTrue(flow.take_preview(ticket)[0].is_file())

    def test_shutdown_only_local_portable_service_with_token(self):
        httpd = s.LocalServer(("127.0.0.1", 0), s.Handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (httpd.shutdown(), httpd.server_close(), thread.join(2)))
        base = "http://127.0.0.1:" + str(httpd.server_port)
        url = base + "/api/control/stop"
        with self.assertRaises(HTTPError) as response:
            urlopen(Request(url, data=b"{}", method="POST",
                            headers={"Content-Type": "application/json"}),timeout=4)
        self.assertEqual(response.exception.code, 403)
        response.exception.close()
        request = Request(
            url, data=b"{}", method="POST",
            headers={"Content-Type": "application/json", "X-Local-Token": s.TOKEN}
        )
        with urlopen(request, timeout=4) as reply:
            self.assertTrue(json.load(reply)["ok"])
        thread.join(timeout=3)
        self.assertFalse(thread.is_alive(), "Servidor portátil não fechou")

    def test_database_handles_closed_before_temp_cleanup(self):
        """A edição, o backup e a consulta não devem deixar .db travados."""
        # prepare_send e list_accounts sao somente leitura. Desde a remocao
        # das TAGs, este teste deixou de realizar uma escrita e, portanto,
        # nao gerava o backup que tentava renomear.
        s.edit_account(1, {
            "fornecedor": "PROVA SEM PDF", "valor": 124.50,
            "vencimento": date.today().isoformat(),
            "observacoes": "Edicao para verificar backup e fechamento de conexoes",
        })
        s.prepare_send(1)
        s.list_accounts()
        backups = list((self.root / "backups").glob("*.db"))
        self.assertEqual(len(backups), 1, "A primeira edicao deve criar um backup SQLite")
        backup = backups[0]
        # Em Windows, renomear um arquivo aberto pelo SQLite dá WinError 32.
        renamed = backup.with_suffix(".renamed")
        backup.rename(renamed)
        renamed.rename(backup)
        moved = self.db.with_suffix(".moved")
        self.db.rename(moved)
        moved.rename(self.db)

    def test_batch_send_requires_clipboard_confirmation(self):
        prepared = s.prepare_batch_send({"ids": [1]})
        self.assertIn("VALOR: R$ 123,45", prepared["text"])
        with s.connection() as conn:
            self.assertFalse(s.account(conn, 1)["enviado_pagamento_em"])
        with self.assertRaises(ValueError):
            s.confirm_batch_send({"nonce": "invalido"})
        confirmed = s.confirm_batch_send({"nonce": prepared["nonce"]})
        self.assertEqual(confirmed["count"], 1)
        with s.connection() as conn:
            self.assertTrue(s.account(conn, 1)["enviado_pagamento_em"])
        with self.assertRaises(ValueError):
            s.confirm_batch_send({"nonce": prepared["nonce"]})

    def test_batch_pay_keeps_real_results_and_does_not_duplicate(self):
        new_id = s.create_account({
            "fornecedor": "SEGUNDO", "valor": 88.0,
            "vencimento": "2026-12-12"
        })
        result = s.batch_pay({
            "ids": [1, new_id], "data_pagamento": date.today().isoformat()
        })
        self.assertEqual(result["count"], 2)
        self.assertEqual(result["errors"], {})
        repeated = s.batch_pay({
            "ids": [1, new_id], "data_pagamento": date.today().isoformat()
        })
        self.assertEqual(repeated["count"], 0)
        self.assertEqual(len(repeated["errors"]), 2)

    def test_folder_config_shared_with_desktop_and_keeps_existing_folder(self):
        target = self.root / "PASTA BOLETOS"
        target.mkdir()
        info = s.set_document_folder({"folder": str(target)})
        self.assertTrue(info["configured"])
        self.assertEqual(info["folder"], str(target))
        self.assertEqual(s.get_document_folder()["folder"], str(target))
        self.assertEqual(
            json.loads((self.root / "config_documentos.json").read_text(
                encoding="utf-8"))["pasta_base"], str(target)
        )
        with self.assertRaises(FileNotFoundError):
            s.set_document_folder({"folder": str(self.root / "inexistente")})
        self.assertEqual(s.get_document_folder()["folder"], str(target))

    def _real_pdf(self, title="Teste de PDF"):
        import fitz
        doc = fitz.open()
        page = doc.new_page()
        page.insert_text((72, 72), title)
        content = doc.tobytes()
        doc.close()
        return content

    def test_ocr_preview_requires_confirmation_and_preserves_corrected_fields(self):
        """Motor OCR não grava registros; cadastro e PDF só após confirmação."""
        from portable_app import pdf_workflows as flow
        flow.PREVIEWS.clear()
        self.addCleanup(flow.PREVIEWS.clear)
        data = self._real_pdf("Beneficiario ORIGINAL TESTE")
        with patch("portable_app.pdf_intelligence.analyze_pdf", return_value={
            "engine": "desktop-ocr-v2",
            "fields": {"fornecedor": "ORIGINAL", "valor": 99.50,
                       "vencimento": "2026-11-07", "observacoes": "PDF DE TESTE.pdf"},
            "insecure_fields": ["recebedor"],
        }):
            preview = flow.preview(
                data, "documento.pdf", self.root,
                lambda _: {"fields": {"fornecedor": "ORIGINAL", "valor": 99.50,
                                      "vencimento": "2026-11-07",
                                      "observacoes": "PDF DE TESTE.pdf"}}
            )
        self.assertEqual(s.list_accounts()["count"], 1)
        self.assertTrue((self.root / "portable_staging").exists())
        with patch.object(s.pdf_intelligence, "learn_from_confirmed",
                          return_value={"learned": True}) as learn:
            result = s.create_account_from_preview({
                "ticket": preview["ticket"],
                "fornecedor": "CORRIGIDO PELO USUARIO",
                "valor": "99.50", "vencimento": "2026-11-07",
                "observacoes": "BOLETO REVISADO.pdf",
            })
        self.assertEqual(s.list_accounts()["count"], 2)
        with s.connection() as conn:
            info = s.account(conn, result["id"])
        self.assertEqual(info["fornecedor"], "CORRIGIDO PELO USUARIO")
        self.assertEqual(info["observacoes"], "BOLETO REVISADO.pdf")
        self.assertEqual(Path(info["pdf_conta"]).name, "BOLETO REVISADO.pdf")
        self.assertEqual(Path(info["pdf_conta"]).read_bytes(), data)
        self.assertTrue(result["learning"]["learned"])
        self.assertEqual(learn.call_args.args[1]["fornecedor"], "CORRIGIDO PELO USUARIO")
        with self.assertRaises(ValueError):
            s.create_account_from_preview({
                "ticket": preview["ticket"], "fornecedor": "OUTRA",
                "valor": 99, "vencimento": "2026-11-07"
            })


    def test_new_pdf_preview_uses_original_filename_even_when_ocr_suggests_another_name(self):
        """Nome exibido vem do PDF, nao de Observacoes sugeridas pelo OCR."""
        from portable_app import pdf_workflows as flow
        flow.PREVIEWS.clear()
        self.addCleanup(flow.PREVIEWS.clear)
        contents = self._real_pdf("BOLETO DE OUTUBRO")
        result = flow.preview(
            contents, r"C:\\Documentos\\NOTA DE OUTUBRO.pdf", self.root,
            lambda _: {"fields": {
                "fornecedor": "TESTE", "valor": 78.90,
                "vencimento": "2026-10-30",
                "observacoes": "TEXTO OCR QUE NAO DEVE VIRAR NOME.pdf",
            }},
        )
        self.assertEqual(result["original_filename"], "NOTA DE OUTUBRO.pdf")
        self.assertEqual(flow.take_preview(result["ticket"])[1], "NOTA DE OUTUBRO.pdf")

    def test_new_pdf_blank_observations_preserve_original_filename_and_record(self):
        """Vazio na confirmacao: nome original persiste no cadastro e arquivo."""
        from portable_app import pdf_workflows as flow
        flow.PREVIEWS.clear()
        self.addCleanup(flow.PREVIEWS.clear)
        contents = self._real_pdf("ARQUIVO SEM OBSERVACOES")
        result = flow.preview(
            contents, "CONTA ORIGINAL.pdf", self.root,
            lambda _: {"fields": {
                "fornecedor": "TESTE", "valor": 134.20,
                "vencimento": "2026-12-10",
            }},
        )
        self.assertEqual(result["original_filename"], "CONTA ORIGINAL.pdf")
        with patch.object(s.pdf_intelligence, "learn_from_confirmed", return_value={}):
            committed = s.create_account_from_preview({
                "ticket": result["ticket"], "fornecedor": "FORNECEDOR",
                "valor": 134.20, "vencimento": "2026-12-10",
                "observacoes": "   ",
            })
        with s.connection() as conn:
            record = s.account(conn, committed["id"])
        self.assertEqual(record["observacoes"], "CONTA ORIGINAL.pdf")
        self.assertEqual(Path(record["pdf_conta"]).name, "CONTA ORIGINAL.pdf")
        self.assertEqual(Path(record["pdf_conta"]).read_bytes(), contents)

    def test_new_pdf_custom_observations_rename_file_and_receipt_keeps_that_name(self):
        """Renomeia so na confirmacao inicial; anexar comprovante nao renomeia."""
        from portable_app import pdf_workflows as flow
        flow.PREVIEWS.clear()
        self.addCleanup(flow.PREVIEWS.clear)
        base = self.root / "BOLETOS PRINCIPAIS"
        base.mkdir()
        (self.root / "config_documentos.json").write_text(
            json.dumps({"pasta_base": str(base)}, ensure_ascii=False), encoding="utf-8"
        )
        bill = self._real_pdf("BOLETO")
        proof = self._real_pdf("COMPROVANTE")
        result = flow.preview(
            bill, "nome que veio do banco.pdf", self.root,
            lambda _: {"fields": {
                "fornecedor": "COBRANCA", "valor": 215.30,
                "vencimento": "2026-12-10",
            }},
        )
        with patch.object(s.pdf_intelligence, "learn_from_confirmed", return_value={}):
            committed = s.create_account_from_preview({
                "ticket": result["ticket"], "fornecedor": "COBRANCA",
                "valor": 215.30, "vencimento": "2026-12-10",
                "observacoes": "DOCUMENTO FINAL PERSONALIZADO",
            })
        account_id = committed["id"]
        saved_path = s.pdf_path(account_id)
        self.assertEqual(saved_path.name, "DOCUMENTO FINAL PERSONALIZADO.pdf")
        self.assertEqual(saved_path.parent, base / "BOLETOS 2026" / "12 - DEZEMBRO")
        merged = s.register_payment_with_receipt(account_id, date.today().isoformat(), proof)
        self.assertTrue(merged["merged"])
        self.assertEqual(s.pdf_path(account_id), saved_path)
        self.assertEqual(saved_path.name, "DOCUMENTO FINAL PERSONALIZADO.pdf")
        with s.connection() as conn:
            record = s.account(conn, account_id)
        self.assertEqual(record["observacoes"], "DOCUMENTO FINAL PERSONALIZADO")
        self.assertEqual(Path(record["pdf_conta"]), saved_path)
        import fitz
        with fitz.open(str(saved_path)) as document:
            self.assertEqual(document.page_count, 2)

    def test_preview_same_pdf_is_blocked_even_with_different_fields(self):
        from portable_app import pdf_workflows as flow
        flow.PREVIEWS.clear()
        self.addCleanup(flow.PREVIEWS.clear)
        data = self._real_pdf("Mesmo boleto")
        def analyzer(_):
            return {"fields": {"fornecedor": "EXEMPLO", "valor": 20.0,
                               "vencimento": "2026-11-20"}}
        first = flow.preview(data, "repetido.pdf", self.root, analyzer)
        with patch.object(s.pdf_intelligence, "learn_from_confirmed", return_value={}):
            s.create_account_from_preview({
                "ticket": first["ticket"], **first["fields"]
            })
        second = flow.preview(data, "repetido.pdf", self.root, analyzer)
        with self.assertRaisesRegex(ValueError, "já está cadastrado"):
            s.create_account_from_preview({
                "ticket": second["ticket"], "fornecedor": "NOME DIFERENTE",
                "valor": 99.99, "vencimento": "2028-02-01"
            })
        self.assertEqual(s.list_accounts()["count"], 2)

    def test_receipt_rolls_back_pdf_when_database_insert_fails(self):
        """Falha depois da mesclagem não pode destruir o boleto."""
        bill = self._real_pdf("PDF ORIGINAL")
        proof = self._real_pdf("PAGAMENTO FAKE")
        s.upload_pdf(1, bill, "boleto.pdf")
        target = s.pdf_path(1)
        before = target.read_bytes()
        with patch.object(s, "stamp", side_effect=RuntimeError("Falha simulada DB")):
            with self.assertRaisesRegex(RuntimeError, "Falha simulada DB"):
                s.register_payment_with_receipt(1, date.today().isoformat(), proof)
        self.assertEqual(target.read_bytes(), before)
        self.assertEqual(s.list_accounts()["accounts"][0]["status"] != "Paga", True)
        self.assertFalse(list(target.parent.glob("*.restore.pdf")))

    def test_receipt_keeps_original_backup_if_windows_blocks_restore(self):
        """Se a restauração falhar, o backup não pode ser excluído pelo finally."""
        bill = self._real_pdf("BOLETO RESERVA")
        proof = self._real_pdf("COMPROVANTE RESERVA")
        s.upload_pdf(1, bill, "boleto.pdf")
        target = s.pdf_path(1)
        replace_orig = s.os.replace

        def replace_checked(src, dst):
            if str(src).endswith(".restore.pdf"):
                raise PermissionError("WinError 32 simulado: arquivo em uso")
            return replace_orig(src, dst)

        with patch.object(s.os, "replace", side_effect=replace_checked):
            with patch.object(s, "stamp", side_effect=RuntimeError("Falha simulada DB")):
                with self.assertRaisesRegex(RuntimeError, "PRESERVADO"):
                    s.register_payment_with_receipt(1, date.today().isoformat(), proof)

        backup = list(target.parent.glob("*.restore.pdf"))
        self.assertEqual(len(backup), 1)
        self.assertEqual(backup[0].read_bytes(), bill)
        self.assertNotEqual(target.read_bytes(), bill)

    def test_portable_sync_is_not_started_when_cloud_is_disabled(self):
        with patch.object(s.sync_runtime.cloud_sync, "cloud_enabled", return_value=False):
            with patch.object(s.sync_runtime.subprocess, "Popen") as spawn:
                result = s.sync_runtime.ensure_running()
                self.assertFalse(result["configured"])
                spawn.assert_not_called()

    def test_readonly_database_audit_does_not_change_any_bytes(self):
        from portable_app import verify_data
        before = self.db.read_bytes()
        with patch.object(verify_data, "DB", self.db):
            report = verify_data.audit()
        after = self.db.read_bytes()
        self.assertEqual(before, after)
        self.assertEqual(report["database_integrity"], "ok")
        self.assertEqual(report["accounts"], 1)
        self.assertTrue(report["no_database_changes"])

    def _clone_same_due_amount_for_receipt_check(self, other_code=""):
        with s.connection(write=True) as conn:
            conn.execute("UPDATE contas SET fornecedor=?,codigo_pagamento=? WHERE id=1",
                         ("RECEITA FEDERAL", "12345678901234567890123456789012345678901234567"))
            cursor = conn.execute(
                "INSERT INTO contas(fornecedor,valor,vencimento,codigo_pagamento,"
                "observacoes,criado_em,atualizado_em) VALUES(?,?,?,?,?,?,?)",
                ("RECEITA FEDERAL",123.45,date.today().isoformat(),
                 other_code or "76543210987654321098765432109876543210987654321",
                 "Outra cobranca",s.stamp(),s.stamp())
            )
            return cursor.lastrowid

    def test_wrong_account_receipt_identifier_blocks_before_pdf_merge(self):
        second = self._clone_same_due_amount_for_receipt_check()
        original = self._real_pdf("BOLETO ORIGINAL")
        s.upload_pdf(1, original, "BOLETO.pdf")
        path = s.pdf_path(1)
        before = path.read_bytes()
        proof = self._real_pdf(
            "LINHA DIGITAVEL: 76543210987654321098765432109876543210987654321"
        )
        verified = s.check_receipt_for_account(1, proof)
        self.assertEqual(verified["status"], "conflict")
        self.assertEqual(verified["matched_account_id"], second)
        with self.assertRaisesRegex(ValueError, "corresponde à conta"):
            s.register_payment_with_receipt(1, date.today().isoformat(), proof,
                                            manual_confirmed=True)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(s.list_accounts()["count"], 2)
        self.assertNotEqual(s.list_accounts()["accounts"][0]["status"], "Paga")

    def test_identical_accounts_force_explicit_confirmation_before_merge(self):
        second = self._clone_same_due_amount_for_receipt_check()
        original = self._real_pdf("BOLETO ORIGINAL")
        s.upload_pdf(1, original, "BOLETO.pdf")
        path = s.pdf_path(1)
        before = path.read_bytes()
        proof = self._real_pdf("COMPROVANTE SEM NUMERO")
        check = s.check_receipt_for_account(1, proof)
        self.assertEqual(check["status"], "ambiguous")
        self.assertTrue(check["manual_required"])
        with self.assertRaisesRegex(ValueError, "Confirme a associação"):
            s.register_payment_with_receipt(1, date.today().isoformat(), proof)
        self.assertEqual(path.read_bytes(), before)
        saved = s.register_payment_with_receipt(
            1, date.today().isoformat(), proof, manual_confirmed=True
        )
        self.assertTrue(saved["merged"])
        with s.connection() as conn:
            row = conn.execute(
                "SELECT resultado_conferencia,detalhes_conferencia "
                "FROM pagamentos WHERE conta_id=1"
            ).fetchone()
        self.assertEqual(row["resultado_conferencia"], "Confirmado pelo usuário")
        self.assertIn("SHA256:", row["detalhes_conferencia"])
        # A lista exibe contas em aberto primeiro; nao presumir que a
        # primeira linha e a conta que recebeu o comprovante.
        by_id = {item["id"]: item for item in s.list_accounts()["accounts"]}
        self.assertEqual(by_id[1]["status"], "Paga")
        self.assertNotEqual(by_id[second]["status"], "Paga")

    def test_receipt_hash_reuse_blocked_even_when_user_confirms(self):
        self._clone_same_due_amount_for_receipt_check()
        proof = self._real_pdf("COMPROVANTE DUPLICADO")
        s.register_payment_with_receipt(
            1, date.today().isoformat(), proof, manual_confirmed=True
        )
        with self.assertRaisesRegex(ValueError, "já foi usado"):
            s.register_payment_with_receipt(
                2, date.today().isoformat(), proof, manual_confirmed=True
            )
        with s.connection() as conn:
            total = conn.execute("SELECT COUNT(*) FROM pagamentos").fetchone()[0]
        self.assertEqual(total, 1)

    def test_drop_receipt_global_identification_finds_other_account_without_writing(self):
        second = self._clone_same_due_amount_for_receipt_check()
        receipt = self._real_pdf(
            "LINHA DIGITAVEL: 76543210987654321098765432109876543210987654321"
        )
        report = s.identify_receipt(receipt)
        self.assertEqual(report["status"], "verified")
        self.assertEqual(report["matched_account_id"], second)
        self.assertEqual(s.list_accounts()["count"], 2)
        with s.connection() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM pagamentos").fetchone()[0], 0)

    def test_drop_receipt_identify_route_does_not_register_or_merge(self):
        second = self._clone_same_due_amount_for_receipt_check()
        original = self._real_pdf("BOLETO ORIGINAL")
        s.upload_pdf(1, original, "boleto.pdf")
        path = s.pdf_path(1)
        before = path.read_bytes()
        proof = self._real_pdf(
            "LINHA DIGITAVEL: 76543210987654321098765432109876543210987654321"
        )
        httpd = s.LocalServer(("127.0.0.1", 0), s.Handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (httpd.shutdown(), httpd.server_close(), thread.join(2)))
        endpoint = "http://127.0.0.1:" + str(httpd.server_port) + "/api/receipts/identify"
        req = Request(endpoint, data=proof, method="POST",
                      headers={"X-Local-Token": s.TOKEN,
                               "Content-Type": "application/pdf"})
        with urlopen(req, timeout=5) as response:
            report = json.load(response)
        self.assertTrue(report["ok"])
        self.assertEqual(report["matched_account_id"], second)
        self.assertEqual(report["status"], "verified")
        self.assertEqual(path.read_bytes(), before)
        with s.connection() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM pagamentos").fetchone()[0], 0)

    def test_drag_and_drop_receipt_only_routes_by_filename_not_payment_identity(self):
        frontend = (s.WEB_DIR / "app.js").read_text(encoding="utf-8")
        self.assertIn("function isReceiptFilename(name)", frontend)
        self.assertIn("comprovante|pagamento", frontend)
        self.assertIn("if(isReceiptFilename(files[0].name))importDroppedReceipt(files[0])", frontend)
        self.assertIn("else importNewPDF(files[0])", frontend)
        self.assertIn("/api/receipts/eligible", frontend)
        # Recebedor + valor + vencimento listam TODOS os elegíveis.
        # Apenas um clique explícito em Confirmar chama o pagamento.
        self.assertIn("function confirmEligibleReceipt(file, report)", frontend)
        self.assertIn("showModal('Conferir comprovante'", frontend)
        self.assertIn("confirmEligibleReceipt(file,report)", frontend)
        self.assertIn("name=\"receiptEligible\"", frontend)
        self.assertIn("'X-Receipt-Eligible-Confirmed':'yes'", frontend)
        self.assertIn("'X-Paid-Date':paidOn", frontend)
        self.assertIn("if(report.status!=='eligible'", frontend)
        # O fluxo antigo de pagamento manual permanece disponivel.
        self.assertIn("function payModal(a)", frontend)
        self.assertIn("X-Receipt-Manual-Confirmed", frontend)

    def _make_receipt_for_eligible_tests(self):
        today = date.today().strftime("%d/%m/%Y")
        return self._real_pdf(
            "Comprovante Pix\n"
            "Dados de quem recebeu\n"
            "Nome: RECEITA FEDERAL\n"
            "Valor: R$ 123,45\n"
            "Vencimento: " + today + "\n"
            "Data do débito: " + today + "\n"
            "Identificador: 07012626564439319046470798"
        )

    def test_compound_receipt_atomic_and_duplicate_block(self):
        with s.connection(write=True) as conn:
            s.holerites.bootstrap(conn)
            s.holerites.save_employee(conn,{"nome":"PESSOA TESTE","chave_pix":"teste@example.com"})
        first=s.create_account({"fornecedor":"PESSOA TESTE","valor":200,"vencimento":"2026-11-18"})
        second=s.create_account({"fornecedor":"PESSOA TESTE","valor":100,"vencimento":"2026-11-30"})
        receipt=self._real_pdf("Comprovante Pix\nBeneficiario: PESSOA TESTE\nValor pago: R$ 300,00")
        result=s.eligible_receipt_accounts(receipt)
        self.assertEqual(result["status"],"compound")
        self.assertEqual(result["combinations"],[[first,second]])
        with self.assertRaises(ValueError):
            s.register_compound_receipt([first,1],"2026-12-01",receipt)
        original=self._real_pdf("BOLETO ORIGINAL")
        s.upload_pdf(first,original,"boleto.pdf")
        before=s.pdf_path(first).read_bytes()
        from portable_app import compound_pdf
        other=self._real_pdf("SEGUNDO BOLETO")
        s.upload_pdf(second,other,"segundo.pdf")
        other_before=s.pdf_path(second).read_bytes()
        # Reconstitui também o formato antigo: dois PDFs com o mesmo comprovante ao final.
        import tempfile
        import fitz
        with tempfile.TemporaryDirectory() as folder:
            x=Path(folder)/"a.pdf"
            y=Path(folder)/"b.pdf"
            s.pdf_workflows.merge_receipt(s.pdf_path(first),receipt,x)
            s.pdf_workflows.merge_receipt(s.pdf_path(second),receipt,y)
            recovered,pages=compound_pdf.recover_legacy([x.read_bytes(),y.read_bytes()],30000,"2026-12-01",None)
            self.assertEqual(pages,3)
            with fitz.open(stream=recovered,filetype="pdf") as doc:
                self.assertIn("BOLETO ORIGINAL",doc[0].get_text())
                self.assertIn("SEGUNDO BOLETO",doc[1].get_text())
                self.assertIn("300,00",doc[2].get_text())
        with patch.object(compound_pdf,"merge_compound",side_effect=RuntimeError("Falha simulada")):
            with self.assertRaises(RuntimeError):
                s.register_compound_receipt([first,second],"2026-12-01",receipt)
        self.assertEqual(s.pdf_path(first).read_bytes(),before)
        self.assertEqual(s.pdf_path(second).read_bytes(),other_before)
        with s.connection() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM pagamentos").fetchone()[0],0)
        result=s.register_compound_receipt([first,second],"2026-12-01",receipt)
        self.assertEqual(result["paid"],[first,second])
        final=s.pdf_path(first).read_bytes()
        self.assertEqual(final,s.pdf_path(second).read_bytes())
        with fitz.open(stream=final,filetype="pdf") as doc:
            self.assertEqual(len(doc),3)
            self.assertIn("BOLETO ORIGINAL",doc[0].get_text())
            self.assertIn("SEGUNDO BOLETO",doc[1].get_text())
            self.assertIn("300,00",doc[2].get_text())
        with s.connection() as conn:
            rows=conn.execute("SELECT conta_id,valor_pago,pdf_comprovante,detalhes_conferencia FROM pagamentos ORDER BY conta_id").fetchall()
            self.assertEqual([r["conta_id"] for r in rows],[first,second])
            self.assertEqual(sum(r["valor_pago"] for r in rows),300)
            self.assertTrue(all(Path(r["pdf_comprovante"]).is_file() and "GRUPO:"+result["group"] in r["detalhes_conferencia"] for r in rows))
        with self.assertRaises(ValueError):
            s.register_compound_receipt([first,second],"2026-12-01",receipt)

    def test_eligible_receipt_endpoint_lists_both_accounts_read_only(self):
        second = self._clone_same_due_amount_for_receipt_check()
        original = self._real_pdf("BOLETO ORIGINAL")
        s.upload_pdf(1, original, "boleto.pdf")
        previous = s.pdf_path(1).read_bytes()
        receipt = self._make_receipt_for_eligible_tests()
        report = s.eligible_receipt_accounts(receipt)
        self.assertEqual(report["status"], "eligible")
        self.assertEqual(report["candidate_ids"], [1, second])
        self.assertIsNone(report["matched_account_id"])
        self.assertEqual(s.pdf_path(1).read_bytes(), previous)
        with s.connection() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM pagamentos").fetchone()[0], 0)

    def test_eligible_selection_requires_confirmation_and_pays_only_chosen(self):
        second = self._clone_same_due_amount_for_receipt_check()
        receipt = self._make_receipt_for_eligible_tests()
        today = date.today().isoformat()
        # Sem a confirmação explícita, a ambiguidade mantém o pagamento bloqueado.
        with self.assertRaisesRegex(ValueError, "Confirme a associação"):
            s.register_payment_with_receipt(second, today, receipt)
        with s.connection() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM pagamentos").fetchone()[0], 0)
        saved = s.register_payment_with_receipt(
            second, today, receipt, eligible_confirmed=True)
        self.assertTrue(saved["paid"])
        with s.connection() as conn:
            rows = conn.execute("SELECT conta_id,resultado_conferencia "
                                "FROM pagamentos").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["conta_id"], second)
        self.assertEqual(rows[0]["resultado_conferencia"], "Confirmado pelo usuário")
        by_id = {a["id"]: a for a in s.list_accounts()["accounts"]}
        self.assertEqual(by_id[second]["status"], "Paga")
        self.assertNotEqual(by_id[1]["status"], "Paga")

    def test_eligible_selection_revalidates_account_before_merging(self):
        second = self._clone_same_due_amount_for_receipt_check()
        receipt = self._make_receipt_for_eligible_tests()
        s.upload_pdf(second, self._real_pdf("BOLETO ORIGINAL"), "boleto.pdf")
        path = s.pdf_path(second)
        previous = path.read_bytes()
        # Entre análise e confirmação, os dados da conta foram alterados.
        with s.connection(write=True) as conn:
            conn.execute("UPDATE contas SET valor=? WHERE id=?", (999, second))
        with self.assertRaisesRegex(ValueError, "não é elegível"):
            s.register_payment_with_receipt(second, date.today().isoformat(),
                                            receipt, eligible_confirmed=True)
        self.assertEqual(path.read_bytes(), previous)
        with s.connection() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM pagamentos").fetchone()[0], 0)

    def test_darf_receipt_uses_specific_codes_not_missing_recipient_and_due(self):
        pieces = ["85820000000", "25000385262", "95070126266", "88452619708"]
        original_code = " ".join(piece + "8" for piece in pieces)
        receipt_code = " ".join(pieces)
        with s.connection(write=True) as conn:
            conn.execute("UPDATE contas SET fornecedor=?, valor=?, vencimento=?, "
                         "codigo_pagamento=? WHERE id=1",
                         ("RECEITA FEDERAL", 25, "2026-10-21", original_code))
        content = (
            "Comprovante de pagamento DARF Numerado\n"
            "Numero de controle: 887766554433221100\n"
            "Codigo de barras: " + receipt_code + "\n"
            "Data do pagamento: 13/10/2026\n"
            "Numero do documento: 07.01.11111.2222222-3\n"
            "Valor total: R$ 25,00"
        )
        proof = self._real_pdf(content)
        found = s.eligible_receipt_accounts(proof)
        self.assertEqual(found["status"], "eligible")
        self.assertEqual(found["candidate_ids"], [1])
        self.assertEqual(found["receipt_type"], "darf")
        # A busca somente leitura nao pode cadastrar ou pagar.
        with s.connection() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM pagamentos").fetchone()[0], 0)
        paid = s.register_payment_with_receipt(
            1, "2026-10-13", proof, eligible_confirmed=True
        )
        self.assertTrue(paid["paid"])
        with s.connection() as conn:
            payment = conn.execute(
                "SELECT conta_id, detalhes_conferencia FROM pagamentos"
            ).fetchone()
        self.assertEqual(payment["conta_id"], 1)
        self.assertIn("DARFCTRL:887766554433221100", payment["detalhes_conferencia"])
        # Mesmo numero de controle bancario em outro PDF segue bloqueado.
        changed_receipt = self._real_pdf(content + "\nSegunda via do comprovante")
        self.assertEqual(s.eligible_receipt_accounts(changed_receipt)["status"], "conflict")

    def test_bradesco_receipt_automatically_registers_on_unique_identifier(self):
        code = "07012626564439319046470798"
        sample = self._real_pdf(
            "Identificador: " + code
        )
        with s.connection(write=True) as conn:
            conn.execute("UPDATE contas SET fornecedor=?,valor=?,vencimento=?,"
                         "codigo_pagamento=? WHERE id=1",
                         ("RECEITA FEDERAL", 25, "2026-10-21", code))
        identified = s.identify_receipt(sample)
        self.assertEqual(identified["matched_account_id"], 1)
        self.assertEqual(identified["status"], "verified")
        # Sem data/valor: nunca registrar automaticamente.
        with self.assertRaisesRegex(ValueError, "data de pagamento"):
            s.register_payment_with_receipt(1, "2026-10-13", sample,
                                            auto_verified=True)
        with s.connection() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM pagamentos").fetchone()[0], 0)

    def test_receipt_verify_endpoint_is_read_only_and_reports_matching_account(self):
        second = self._clone_same_due_amount_for_receipt_check()
        proof = self._real_pdf(
            "LINHA DIGITAVEL: 76543210987654321098765432109876543210987654321"
        )
        httpd = s.LocalServer(("127.0.0.1", 0), s.Handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (httpd.shutdown(), httpd.server_close(), thread.join(2)))
        target = "http://127.0.0.1:" + str(httpd.server_port) + "/api/accounts/1/verify-receipt"
        request = Request(target, data=proof, method="POST",
                          headers={"X-Local-Token": s.TOKEN,
                                   "Content-Type": "application/pdf"})
        with urlopen(request, timeout=5) as response:
            result = json.load(response)
        self.assertEqual(result["status"], "conflict")
        self.assertEqual(result["matched_account_id"], second)
        self.assertNotIn("sha256", result)
        self.assertEqual(s.list_accounts()["count"], 2)
        with s.connection() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM pagamentos").fetchone()[0], 0)

    def test_photo_receipt_needs_confirmation_and_merges_into_one_pdf(self):
        from PIL import Image, ImageDraw
        bill = self._real_pdf("BOLETO ORIGINAL FOTO")
        s.upload_pdf(1, bill, "boleto.pdf")
        original = s.pdf_path(1)
        before = original.read_bytes()
        img = Image.new("RGB", (720, 1020), "white")
        ImageDraw.Draw(img).text((35, 50), "COMPROVANTE DE PAGAMENTO", fill="black")
        buffer = BytesIO()
        img.save(buffer, format="JPEG", quality=93)
        image = buffer.getvalue()

        httpd = s.LocalServer(("127.0.0.1", 0), s.Handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (httpd.shutdown(), httpd.server_close(), thread.join(2)))
        base = f"http://127.0.0.1:{httpd.server_port}/api/accounts/1"
        common = {"Content-Type": "image/jpeg", "X-Local-Token": s.TOKEN}

        verify = Request(base + "/verify-receipt", data=image,
                         headers=common, method="POST")
        with urlopen(verify, timeout=15) as response:
            checked = json.load(response)
        self.assertTrue(checked["ok"])
        self.assertTrue(checked["manual_required"])
        self.assertIn("Imagem convertida para PDF", checked["reason"])
        self.assertEqual(original.read_bytes(), before)

        unconfirmed = Request(
            base + "/pay-with-receipt", data=image, method="POST",
            headers={**common, "X-Paid-Date": date.today().isoformat()}
        )
        with self.assertRaises(HTTPError) as rejected:
            urlopen(unconfirmed, timeout=15)
        self.assertEqual(rejected.exception.code, 400)
        rejected.exception.close()
        self.assertEqual(original.read_bytes(), before)
        self.assertEqual(s.list_accounts()["accounts"][0]["status"], "Vencida")

        confirmed = Request(
            base + "/pay-with-receipt", data=image, method="POST",
            headers={**common, "X-Paid-Date": date.today().isoformat(),
                     "X-Receipt-Manual-Confirmed": "yes"}
        )
        with urlopen(confirmed, timeout=15) as response:
            saved = json.load(response)
        self.assertTrue(saved["ok"])
        self.assertTrue(saved["merged"])
        self.assertEqual(saved["pages"], 2)
        self.assertEqual(s.pdf_path(1), original)
        self.assertEqual(s.pdf_path(1, receipt=True), original)
        import fitz
        with fitz.open(str(original)) as document:
            self.assertEqual(document.page_count, 2)
            self.assertIn("BOLETO ORIGINAL FOTO", document[0].get_text())
            self.assertTrue(document[1].get_images())
        with s.connection() as conn:
            row = conn.execute(
                "SELECT resultado_conferencia,detalhes_conferencia "
                "FROM pagamentos WHERE conta_id=1"
            ).fetchone()
        self.assertEqual(row["resultado_conferencia"], "Confirmado pelo usuário")
        self.assertIn("Imagem do comprovante convertida em PDF", row["detalhes_conferencia"])

        # A mesma foto novamente deve gerar o mesmo hash e ser bloqueada,
        # inclusive em outra conta. Não inserir segundo pagamento.
        second_id = s.create_account({
            "fornecedor": "SEGUNDA CONTA", "valor": 33.25,
            "vencimento": date.today().isoformat(), "observacoes": "Outra conta"
        })
        reused = Request(
            f"http://127.0.0.1:{httpd.server_port}/api/accounts/{second_id}/pay-with-receipt",
            data=image, method="POST",
            headers={**common, "X-Paid-Date": date.today().isoformat(),
                     "X-Receipt-Manual-Confirmed": "yes"}
        )
        with self.assertRaises(HTTPError) as rejected_duplicate:
            urlopen(reused, timeout=15)
        self.assertEqual(rejected_duplicate.exception.code, 400)
        rejected_duplicate.exception.close()
        with s.connection() as conn:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM pagamentos"
            ).fetchone()[0], 1)

    def test_payment_with_receipt_merges_pdf_and_disallows_second_payment(self):
        bill = self._real_pdf("BOLETO ORIGINAL")
        receipt = self._real_pdf("COMPROVANTE DE PAGAMENTO")
        s.upload_pdf(1, bill, "boleto.pdf")
        first = s.pdf_path(1)
        original = first.read_bytes()
        result = s.register_payment_with_receipt(1, date.today().isoformat(), receipt)
        self.assertTrue(result["merged"])
        self.assertEqual(result["pages"], 2)
        import fitz
        with fitz.open(str(s.pdf_path(1))) as doc:
            self.assertEqual(doc.page_count, 2)
            self.assertIn("BOLETO ORIGINAL", doc[0].get_text())
            self.assertIn("COMPROVANTE DE PAGAMENTO", doc[1].get_text())
        self.assertEqual(s.pdf_path(1, receipt=True), s.pdf_path(1))
        new_contents = first.read_bytes()
        self.assertNotEqual(new_contents, original)
        with self.assertRaisesRegex(ValueError, "já está paga"):
            s.register_payment_with_receipt(1, date.today().isoformat(), receipt)
        self.assertEqual(first.read_bytes(), new_contents)
        self.assertEqual(s.list_accounts()["accounts"][0]["status"], "Paga")

    def test_receipt_only_creates_file_when_bill_pdf_is_absent(self):
        receipt = self._real_pdf("COMPROVANTE SEM BOLETO")
        result = s.register_payment_with_receipt(1, date.today().isoformat(), receipt)
        self.assertEqual(result["pages"], 1)
        self.assertTrue(s.pdf_path(1).exists())
        self.assertEqual(s.pdf_path(1, receipt=True), s.pdf_path(1))

    def test_reader_does_not_fabricate_ocr_without_original_engine(self):
        from portable_app import pdf_intelligence as intel
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(intel.ReaderUnavailable):
                intel.find_legacy_engine(Path(tmp))
        self.assertEqual(s.list_accounts()["count"], 1)

    def test_http_api_rejects_request_without_token_or_from_other_origin(self):
        httpd = s.LocalServer(("127.0.0.1", 0), s.Handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (httpd.shutdown(), httpd.server_close(), thread.join(2)))
        base = "http://127.0.0.1:" + str(httpd.server_port)
        with self.assertRaises(HTTPError) as response:
            urlopen(base + "/api/accounts", timeout=4)
        self.assertEqual(response.exception.code, 403)
        response.exception.close()
        with self.assertRaises(HTTPError) as response:
            urlopen(Request(
                base + "/api/accounts",headers={"X-Local-Token": s.TOKEN,
                                                "Origin": "https://outro-site.com"}
            ), timeout=4)
        self.assertEqual(response.exception.code, 403)
        response.exception.close()
        req = Request(base + "/api/accounts",headers={"X-Local-Token":s.TOKEN})
        with urlopen(req, timeout=4) as reply:
            items = json.loads(reply.read())
        self.assertEqual(items["count"], 1)
        with urlopen(base + "/", timeout=4) as reply:
            document = reply.read().decode("utf-8")
        self.assertIn("__CONTAS_TOKEN__", document)
        self.assertNotIn("Ações</th>", document)


if __name__ == "__main__":
    unittest.main()
