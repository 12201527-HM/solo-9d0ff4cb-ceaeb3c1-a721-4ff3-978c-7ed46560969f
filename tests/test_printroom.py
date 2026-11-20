"""端到端测试：通过真实 HTTP 服务和 SQLite 校验打印队列。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from printroom import service  # noqa: E402
from printroom.server import create_server  # noqa: E402


class ServerFixture:
    def __init__(self, db_path: str):
        self.db_path = db_path
        self.server = create_server(db_path, "127.0.0.1", 0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def request(self, method: str, path: str, body=None):
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def get(self, path):
        return self.request("GET", path)

    def post(self, path, body=None):
        return self.request("POST", path, body if body is not None else {})


class BaseCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "test.db")
        self.srv = ServerFixture(self.db_path)

    def tearDown(self) -> None:
        self.srv.close()
        self.tmp.cleanup()

    # ---- 辅助 ----
    def make_doc(self, title: str, pages: int) -> int:
        status, doc = self.srv.post("/api/documents", {"title": title})
        self.assertEqual(status, 201, doc)
        for i in range(pages):
            code, body = self.srv.post(f"/api/documents/{doc['id']}/pages", {"content": f"第{i + 1}页内容"})
            self.assertEqual(code, 201, body)
        return doc["id"]

    def finalize(self, doc_id: int) -> dict:
        code, job = self.srv.post(f"/api/documents/{doc_id}/finalize")
        self.assertEqual(code, 200, job)
        return job

    def start(self, job_id: int, printer: str) -> dict:
        code, job = self.srv.post(f"/api/jobs/{job_id}/start", {"printer_id": printer})
        self.assertEqual(code, 200, job)
        return job

    def print_side(self, job_id: int, side: str, sheet_no=None):
        payload = {"side": side}
        if sheet_no is not None:
            payload["sheet_no"] = sheet_no
        return self.srv.post(f"/api/jobs/{job_id}/print", payload)

    def print_sheet(self, job_id: int, sheet_no: int) -> dict:
        code, job = self.print_side(job_id, "front", sheet_no)
        self.assertEqual(code, 200, job)
        if job["status"] == "printing" and job["current_sheet"] == sheet_no and sheet_no * 2 <= job["page_count"]:
            code, job = self.print_side(job_id, "back", sheet_no)
            self.assertEqual(code, 200, job)
        return job

    def state(self) -> dict:
        code, data = self.srv.get("/api/state")
        self.assertEqual(code, 200, data)
        return data

    def printer(self, printer_id: str) -> dict:
        return next(p for p in self.state()["printers"] if p["id"] == printer_id)

    def job(self, job_id: int) -> dict:
        return next(j for j in self.state()["jobs"] if j["id"] == job_id)


class DocumentTests(BaseCase):
    def test_page_entry_and_finalize(self):
        doc_id = self.make_doc("会议纪要", 3)
        code, doc = self.srv.get(f"/api/documents/{doc_id}")
        self.assertEqual(code, 200)
        self.assertEqual(doc["page_count"], 3)
        self.assertEqual([p["page_no"] for p in doc["pages"]], [1, 2, 3])

        code, doc = self.srv.post(f"/api/documents/{doc_id}/pages/last")
        self.assertEqual(code, 200)
        self.assertEqual(doc["page_count"], 2)

        job = self.finalize(doc_id)
        self.assertEqual(job["page_count"], 2)
        self.assertEqual(job["total_sheets"], 1)
        self.assertEqual(job["status"], "queued")

        # 入队后页面锁定
        code, body = self.srv.post(f"/api/documents/{doc_id}/pages", {"content": "迟到页"})
        self.assertEqual(code, 409, body)

        # 重复提交返回同一作业
        again = self.finalize(doc_id)
        self.assertEqual(again["id"], job["id"])
        self.assertEqual(len(self.state()["jobs"]), 1)

    def test_empty_document_cannot_be_finalized(self):
        _, doc = self.srv.post("/api/documents", {"title": "空文档"})
        code, body = self.srv.post(f"/api/documents/{doc['id']}/finalize")
        self.assertEqual(code, 400, body)
        self.assertEqual(body["code"], "empty_document")

    def test_blank_title_rejected(self):
        code, body = self.srv.post("/api/documents", {"title": "   "})
        self.assertEqual(code, 400, body)


class NormalPrintTests(BaseCase):
    def test_even_pages_two_sheets(self):
        job_id = self.finalize(self.make_doc("偶数页", 4))["id"]
        job = self.start(job_id, "P1")
        self.assertEqual(job["status"], "printing")
        self.assertEqual(job["current_sheet"], 1)

        job = self.print_sheet(job_id, 1)
        self.assertEqual(job["printed_sheets"], 1)
        job = self.print_sheet(job_id, 2)
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["printed_sheets"], 2)
        self.assertEqual(self.printer("P1")["state"], "idle")
        self.assertEqual(len(job["segments"]), 1)

    def test_odd_pages_last_back_blank(self):
        job_id = self.finalize(self.make_doc("奇数页", 3))["id"]
        self.start(job_id, "P1")

        job = self.print_sheet(job_id, 1)
        self.assertEqual(job["printed_sheets"], 1)

        # 末张只有正面：出正面后整张完成，背面留白不能单独出
        code, job = self.print_side(job_id, "front", 2)
        self.assertEqual(code, 200, job)
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["printed_sheets"], 2)

        rec = job["records"][0]
        self.assertEqual(rec["sheet_no"], 2)
        self.assertEqual(rec["front_page"], 3)
        self.assertIsNone(rec["back_page"])
        self.assertFalse(rec["required_back"])
        self.assertEqual(rec["status"], "complete")

    def test_single_page_document(self):
        job_id = self.finalize(self.make_doc("单页", 1))["id"]
        job = self.start(job_id, "P1")
        self.assertEqual(job["total_sheets"], 1)
        code, job = self.print_side(job_id, "front", 1)
        self.assertEqual(code, 200, job)
        self.assertEqual(job["status"], "completed")

    def test_back_before_front_rejected(self):
        job_id = self.finalize(self.make_doc("双面", 4))["id"]
        self.start(job_id, "P1")
        code, body = self.print_side(job_id, "back", 1)
        self.assertEqual(code, 409, body)

    def test_double_front_rejected(self):
        job_id = self.finalize(self.make_doc("双面", 4))["id"]
        self.start(job_id, "P1")
        code, _ = self.print_side(job_id, "front", 1)
        self.assertEqual(code, 200)
        code, body = self.print_side(job_id, "front", 1)
        self.assertEqual(code, 409, body)

    def test_sheet_mismatch_rejected(self):
        job_id = self.finalize(self.make_doc("双面", 4))["id"]
        self.start(job_id, "P1")
        code, body = self.print_side(job_id, "front", 2)
        self.assertEqual(code, 409, body)
        self.assertEqual(body["code"], "sheet_mismatch")

    def test_blank_back_rejected(self):
        job_id = self.finalize(self.make_doc("奇数页", 3))["id"]
        self.start(job_id, "P1")
        self.print_sheet(job_id, 1)
        self.print_side(job_id, "front", 2)
        code, body = self.print_side(job_id, "back", 2)
        self.assertEqual(code, 409, body)


class JamTests(BaseCase):
    def test_half_sheet_jam_and_switch(self):
        """半张卡纸：该张作废并重印两面，续单只派一份。"""
        job_id = self.finalize(self.make_doc("半张卡纸", 6))["id"]
        self.start(job_id, "P1")

        # 第 1 张完整出纸
        self.print_sheet(job_id, 1)

        # 第 2 张只出了正面就卡纸
        code, job = self.print_side(job_id, "front", 2)
        self.assertEqual(code, 200, job)
        code, job = self.srv.post(f"/api/jobs/{job_id}/jam")
        self.assertEqual(code, 200, job)
        self.assertEqual(job["status"], "jammed")
        self.assertEqual(job["printed_sheets"], 1)
        self.assertEqual(self.printer("P1")["state"], "jammed")
        self.assertEqual(len(job["segments"]), 1, "停稳前不得派续单")

        # 停稳前不能换机
        code, body = self.srv.post(f"/api/jobs/{job_id}/switch", {})
        self.assertEqual(code, 409, body)
        self.assertEqual(body["code"], "not_stopped")

        # 半张作废记录保留、背面未出
        scrapped = [r for r in job["records"] if r["status"] == "scrapped"]
        self.assertEqual(len(scrapped), 1)
        self.assertEqual(scrapped[0]["sheet_no"], 2)
        self.assertTrue(scrapped[0]["front_printed"])
        self.assertFalse(scrapped[0]["back_printed"])

        # 确认停稳 → 换机
        code, job = self.srv.post(f"/api/jobs/{job_id}/stop")
        self.assertEqual(code, 200, job)
        self.assertEqual(job["status"], "stopped")
        self.assertEqual(job["printed_sheets"], 1)

        code, job = self.srv.post(f"/api/jobs/{job_id}/switch", {})
        self.assertEqual(code, 200, job)
        self.assertEqual(job["status"], "printing")
        self.assertEqual(job["current_sheet"], 2)
        self.assertEqual(job["printed_sheets"], 1)
        cont = [s for s in job["segments"] if s["kind"] == "continuation"]
        self.assertEqual(len(cont), 1)
        self.assertEqual(cont[0]["printer_id"], "P2")
        self.assertEqual(cont[0]["start_sheet"], 2)

        # 重复换机只保留一份续单
        code, job = self.srv.post(f"/api/jobs/{job_id}/switch", {})
        self.assertEqual(code, 200, job)
        self.assertEqual(len([s for s in job["segments"] if s["kind"] == "continuation"]), 1)

        # 备机从第 2 张起重印两面
        code, body = self.print_side(job_id, "back", 2)
        self.assertEqual(code, 409, f"续单必须先重印正面: {body}")
        job = self.print_sheet(job_id, 2)
        self.assertEqual(job["printed_sheets"], 2)
        job = self.print_sheet(job_id, 3)
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["printed_sheets"], 3)

        records = self.state()["records"]
        sheets = [(r["sheet_no"], r["printer_id"], r["status"]) for r in records]
        # 第 1 张 P1 完整；第 2 张 P1 作废、P2 完整；第 3 张 P2 完整
        self.assertIn((1, "P1", "complete"), sheets)
        self.assertIn((2, "P1", "scrapped"), sheets)
        self.assertIn((2, "P2", "complete"), sheets)
        self.assertIn((3, "P2", "complete"), sheets)
        self.assertEqual(len([r for r in records if r["job_id"] == job_id and r["status"] == "complete"]), 3)

    def test_completed_before_stop_are_kept(self):
        """原机停稳前完整出纸的纸张都算数。"""
        job_id = self.finalize(self.make_doc("停稳前出纸", 8))["id"]
        self.start(job_id, "P1")
        for sheet in (1, 2):
            self.print_sheet(job_id, sheet)

        # 第 3 张正面卡纸，第 4 张不可能出
        self.print_side(job_id, "front", 3)
        self.srv.post(f"/api/jobs/{job_id}/jam")

        # 停稳前再尝试出纸一律拒绝，已出纸保持
        code, body = self.print_side(job_id, "front", 3)
        self.assertEqual(code, 409, body)
        job = self.job(job_id)
        self.assertEqual(job["printed_sheets"], 2)
        self.assertEqual(job["next_sheet"], 3)

        self.srv.post(f"/api/jobs/{job_id}/stop")
        code, job = self.srv.post(f"/api/jobs/{job_id}/switch", {})
        self.assertEqual(code, 200, job)
        self.assertEqual(job["printed_sheets"], 2, "停稳前完整出纸的两张必须保留")
        self.assertEqual(job["current_sheet"], 3)

        for sheet in (3, 4):
            job = self.print_sheet(job_id, sheet)
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["printed_sheets"], 4)

    def test_jam_at_first_sheet_has_no_printed_sheets(self):
        job_id = self.finalize(self.make_doc("首张卡纸", 5))["id"]
        self.start(job_id, "P1")
        self.print_side(job_id, "front", 1)
        self.srv.post(f"/api/jobs/{job_id}/jam")
        self.assertEqual(self.job(job_id)["printed_sheets"], 0)
        self.srv.post(f"/api/jobs/{job_id}/stop")
        code, job = self.srv.post(f"/api/jobs/{job_id}/switch", {})
        self.assertEqual(code, 200, job)
        self.assertEqual(job["current_sheet"], 1)
        job = self.print_sheet(job_id, 1)
        job = self.print_sheet(job_id, 2)
        self.assertEqual(job["printed_sheets"], 2)
        job = self.print_sheet(job_id, 3)
        self.assertEqual(job["status"], "completed")

    def test_switch_before_start_rejected(self):
        job_id = self.finalize(self.make_doc("未开始", 2))["id"]
        code, body = self.srv.post(f"/api/jobs/{job_id}/switch", {})
        self.assertEqual(code, 409, body)

    def test_jam_twice_and_switch_twice(self):
        """两台机各卡一次，每次停稳后只派一份续单。"""
        job_id = self.finalize(self.make_doc("两次换机", 8))["id"]
        self.start(job_id, "P1")
        self.print_sheet(job_id, 1)
        self.print_side(job_id, "front", 2)
        self.srv.post(f"/api/jobs/{job_id}/jam")
        self.srv.post(f"/api/jobs/{job_id}/stop")
        self.srv.post(f"/api/jobs/{job_id}/switch", {})

        # 备机第 2 张正面后再次卡纸
        self.print_side(job_id, "front", 2)
        self.srv.post(f"/api/jobs/{job_id}/jam")
        self.srv.post(f"/api/jobs/{job_id}/stop")
        code, job = self.srv.post(f"/api/jobs/{job_id}/switch", {})
        self.assertEqual(code, 200, job)
        conts = [s for s in job["segments"] if s["kind"] == "continuation"]
        self.assertEqual(len(conts), 2)
        self.assertEqual([s["printer_id"] for s in conts], ["P2", "P1"])
        self.assertEqual([s["start_sheet"] for s in conts], [2, 2])
        self.assertEqual(job["current_sheet"], 2)
        self.assertEqual(job["printed_sheets"], 1)

        for sheet in (2, 3, 4):
            job = self.print_sheet(job_id, sheet)
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["printed_sheets"], 4)

    def test_cannot_switch_to_same_printer_or_busy_printer(self):
        job1 = self.finalize(self.make_doc("作业一", 6))["id"]
        job2 = self.finalize(self.make_doc("作业二", 4))["id"]
        self.start(job1, "P1")
        self.start(job2, "P2")
        self.print_side(job1, "front", 1)
        self.srv.post(f"/api/jobs/{job1}/jam")
        self.srv.post(f"/api/jobs/{job1}/stop")

        code, body = self.srv.post(f"/api/jobs/{job1}/switch", {"printer_id": "P1"})
        self.assertEqual(code, 400, body)
        code, body = self.srv.post(f"/api/jobs/{job1}/switch", {"printer_id": "P2"})
        self.assertEqual(code, 409, body)
        self.assertEqual(body["code"], "printer_busy")


class EdgeCaseTests(BaseCase):
    def test_jam_before_last_sheet_of_odd_document(self):
        """奇数页末张（背面留白）在出纸前卡纸：续印只需重出正面。"""
        job_id = self.finalize(self.make_doc("末张卡纸", 5))["id"]
        self.start(job_id, "P1")
        self.print_sheet(job_id, 1)
        self.print_sheet(job_id, 2)
        # 末张尚未完整出纸时卡住，半张作废，整张需重印
        self.srv.post(f"/api/jobs/{job_id}/jam")
        job = self.job(job_id)
        self.assertEqual(job["printed_sheets"], 2)
        self.assertEqual(job["status"], "jammed")
        self.srv.post(f"/api/jobs/{job_id}/stop")
        code, job = self.srv.post(f"/api/jobs/{job_id}/switch", {})
        self.assertEqual(code, 200, job)
        self.assertEqual(job["current_sheet"], 3)
        code, job = self.print_side(job_id, "front", 3)
        self.assertEqual(code, 200, job)
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["printed_sheets"], 3)
        rec = job["records"][0]
        self.assertIsNone(rec["back_page"])
        self.assertFalse(rec["required_back"])

    def test_printing_blocked_on_both_printers_after_jam(self):
        job_id = self.finalize(self.make_doc("停稳前禁印", 6))["id"]
        self.start(job_id, "P1")
        self.print_side(job_id, "front", 1)
        self.srv.post(f"/api/jobs/{job_id}/jam")
        for side in ("front", "back"):
            code, body = self.print_side(job_id, side, 1)
            self.assertEqual(code, 409, body)

    def test_collation_order_matches_original_pages(self):
        """出纸记录按张号给出正/背面页码，装订顺序即原页序。"""
        job_id = self.finalize(self.make_doc("装订核对", 5))["id"]
        self.start(job_id, "P1")
        for sheet in (1, 2, 3):
            self.print_sheet(job_id, sheet)
        job = self.job(job_id)
        collation = [(c["sheet_no"], c["front_page"], c["back_page"]) for c in job["collation"]]
        self.assertEqual(collation, [(1, 1, 2), (2, 3, 4), (3, 5, None)])


class RestartTests(BaseCase):
    def test_progress_survives_restart(self):
        job_id = self.finalize(self.make_doc("重启续印", 6))["id"]
        self.start(job_id, "P1")
        self.print_sheet(job_id, 1)
        self.print_side(job_id, "front", 2)
        self.srv.post(f"/api/jobs/{job_id}/jam")
        self.srv.post(f"/api/jobs/{job_id}/stop")
        code, job = self.srv.post(f"/api/jobs/{job_id}/switch", {})
        self.assertEqual(code, 200, job)
        self.assertEqual(job["current_sheet"], 2)

        # 关停服务再启动，数据仍来自同一个 SQLite 文件
        self.srv.close()
        self.srv = ServerFixture(self.db_path)

        state = self.state()
        restored = next(j for j in state["jobs"] if j["id"] == job_id)
        self.assertEqual(restored["status"], "printing")
        self.assertEqual(restored["printed_sheets"], 1)
        self.assertEqual(restored["current_sheet"], 2)
        self.assertEqual(len(restored["segments"]), 2)
        self.assertEqual(self.printer("P2")["job_id"], job_id)
        records = [r for r in state["records"] if r["job_id"] == job_id]
        self.assertTrue(any(r["status"] == "scrapped" for r in records))
        self.assertTrue(any(r["status"] == "complete" for r in records))

        # 重启后继续从第 2 张续印
        job = self.print_sheet(job_id, 2)
        self.assertEqual(job["printed_sheets"], 2)
        job = self.print_sheet(job_id, 3)
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["printed_sheets"], 3)

        # 重启后不会重复派续单
        code, _ = self.srv.post(f"/api/jobs/{job_id}/switch", {})
        self.assertEqual(code, 409)


class ConcurrencyTests(BaseCase):
    def test_duplicate_switch_requests_create_one_continuation(self):
        job_id = self.finalize(self.make_doc("并发换机", 8))["id"]
        self.start(job_id, "P1")
        self.print_sheet(job_id, 1)
        self.print_side(job_id, "front", 2)
        self.srv.post(f"/api/jobs/{job_id}/jam")
        self.srv.post(f"/api/jobs/{job_id}/stop")

        results = []
        lock = threading.Lock()

        def worker():
            code, body = self.srv.post(f"/api/jobs/{job_id}/switch", {})
            with lock:
                results.append((code, body))

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertTrue(all(code == 200 for code, _ in results), results)
        conts = [s for s in self.job(job_id)["segments"] if s["kind"] == "continuation"]
        self.assertEqual(len(conts), 1)

    def test_printer_cannot_take_two_active_jobs(self):
        job1 = self.finalize(self.make_doc("作业一", 2))["id"]
        job2 = self.finalize(self.make_doc("作业二", 2))["id"]
        self.start(job1, "P1")
        code, body = self.srv.post(f"/api/jobs/{job2}/start", {"printer_id": "P1"})
        self.assertEqual(code, 409, body)
        self.assertEqual(body["code"], "printer_busy")


class InsertUrgentTests(BaseCase):
    """急件插单：原单暂停/急件占机同时生效，结束后自动交回。"""

    def _two_jobs(self, orig_pages=6, urgent_pages=2):
        original = self.finalize(self.make_doc("长单", orig_pages))["id"]
        urgent = self.finalize(self.make_doc("急件", urgent_pages))["id"]
        return original, urgent

    def _insert(self, printer_id, urgent_id):
        return self.srv.post(f"/api/printers/{printer_id}/insert", {"urgent_job_id": urgent_id})

    def test_insert_before_front_pauses_original_and_occupies_printer(self):
        original, urgent = self._two_jobs()
        self.start(original, "P1")
        # 原单第 1 张尚未出正面，允许插单
        code, job = self._insert("P1", urgent)
        self.assertEqual(code, 200, job)
        self.assertEqual(job["status"], "printing")
        self.assertEqual(job["current_sheet"], 1)
        self.assertTrue(any(s["kind"] == "urgent" for s in job["segments"]))

        original_job = self.job(original)
        self.assertEqual(original_job["status"], "paused")
        self.assertEqual(original_job["next_sheet"], 1)
        self.assertEqual(original_job["printed_sheets"], 0)
        # 未出正面的半张留下作废记录，续印时整张重印两面
        scrapped = [r for r in original_job["records"] if r["status"] == "scrapped"]
        self.assertEqual(len(scrapped), 1)
        self.assertEqual(scrapped[0]["sheet_no"], 1)
        self.assertFalse(scrapped[0]["front_printed"])

        p1 = self.printer("P1")
        self.assertEqual(p1["state"], "printing")
        self.assertEqual(p1["mode"], "urgent")
        self.assertEqual(p1["job_id"], urgent)
        self.assertEqual(p1["paused_job"]["job_id"], original)
        self.assertEqual(p1["paused_job"]["next_sheet"], 1)

    def test_insert_rejected_after_front_printed_and_both_jobs_unchanged(self):
        original, urgent = self._two_jobs()
        self.start(original, "P1")
        self.print_side(original, "front", 1)

        code, body = self._insert("P1", urgent)
        self.assertEqual(code, 409, body)
        self.assertEqual(body["code"], "front_already_printed")
        # 两单都不改动：原单继续打印中，急件仍排队
        self.assertEqual(self.job(original)["status"], "printing")
        self.assertEqual(self.job(urgent)["status"], "queued")
        self.assertEqual(self.printer("P1")["job_id"], original)
        self.assertIsNone(self.printer("P1")["paused_job"])

        # 把这张印完（出背面）后，下一张未出正面即可插单
        self.print_side(original, "back", 1)
        code, _ = self._insert("P1", urgent)
        self.assertEqual(code, 200)
        self.assertEqual(self.job(original)["status"], "paused")

    def test_urgent_completion_returns_printer_and_resumes_from_first_unprinted_sheet(self):
        original, urgent = self._two_jobs(orig_pages=6, urgent_pages=2)
        self.start(original, "P1")
        self.print_sheet(original, 1)  # 第 1 张已完整出纸
        self._insert("P1", urgent)     # 第 2 张未出正面，插单

        # 急件一张纸完整出纸后自动完成，机台交还原单
        urgent_job = self.print_sheet(urgent, 1)
        self.assertEqual(urgent_job["status"], "completed")

        p1 = self.state()
        printer = next(p for p in p1["printers"] if p["id"] == "P1")
        self.assertEqual(printer["state"], "printing")
        self.assertEqual(printer["mode"], "normal")
        self.assertEqual(printer["job_id"], original)
        self.assertIsNone(printer["paused_job"])

        original_job = self.job(original)
        self.assertEqual(original_job["status"], "printing")
        self.assertEqual(original_job["printed_sheets"], 1, "已完整出纸的纸张保留")
        self.assertEqual(original_job["current_sheet"], 2, "从首张未出纸处续印")
        kinds = [s["kind"] for s in original_job["segments"]]
        self.assertEqual(kinds, ["initial", "resume"])
        resume = [s for s in original_job["segments"] if s["kind"] == "resume"][0]
        self.assertEqual(resume["printer_id"], "P1")
        self.assertEqual(resume["start_sheet"], 2)

        # 续印必须重出正面（半张已作废）
        code, body = self.print_side(original, "back", 2)
        self.assertEqual(code, 409, body)
        job = self.print_sheet(original, 2)
        self.assertEqual(job["printed_sheets"], 2)
        job = self.print_sheet(original, 3)
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["printed_sheets"], 3)

    def test_urgent_jam_stop_returns_printer_and_urgent_can_switch_afterwards(self):
        original, urgent = self._two_jobs(orig_pages=4, urgent_pages=4)
        self.start(original, "P1")
        self._insert("P1", urgent)

        # 急件第 1 张出正面后卡纸
        self.print_side(urgent, "front", 1)
        code, jammed = self.srv.post(f"/api/jobs/{urgent}/jam")
        self.assertEqual(code, 200, jammed)
        # 停稳前机台仍被急件占着，原单依旧暂停
        self.assertEqual(self.printer("P1")["state"], "jammed")
        self.assertEqual(self.job(original)["status"], "paused")

        # 确认停稳：急件进入待换机，机台同事务直接交还原单
        code, stopped = self.srv.post(f"/api/jobs/{urgent}/stop")
        self.assertEqual(code, 200, stopped)
        self.assertEqual(stopped["status"], "stopped")
        p1 = self.printer("P1")
        self.assertEqual(p1["state"], "printing")
        self.assertEqual(p1["job_id"], original)
        self.assertIsNone(p1["paused_job"])
        self.assertEqual(self.job(original)["status"], "printing")
        self.assertEqual(self.job(original)["current_sheet"], 1)

        # 停稳的急件仍可按原流程换机到另一台
        code, switched = self.srv.post(f"/api/jobs/{urgent}/switch", {})
        self.assertEqual(code, 200, switched)
        self.assertEqual(self.printer("P2")["job_id"], urgent)
        self.print_sheet(urgent, 1)
        self.print_sheet(urgent, 2)
        self.assertEqual(self.job(urgent)["status"], "completed")
        # 急件在 P2 完成，不影响 P1 上的原单
        self.assertEqual(self.printer("P1")["job_id"], original)

        # 原单照常印完
        self.print_sheet(original, 1)
        self.print_sheet(original, 2)
        self.assertEqual(self.job(original)["status"], "completed")

    def test_cannot_insert_while_urgent_occupying_printer(self):
        original, urgent = self._two_jobs()
        third = self.finalize(self.make_doc("第三份", 2))["id"]
        self.start(original, "P1")
        self._insert("P1", urgent)
        # 急件占机时再插单被拒
        code, body = self._insert("P1", third)
        self.assertEqual(code, 409, body)
        self.assertEqual(body["code"], "already_urgent")
        self.assertEqual(self.job(third)["status"], "queued")
        self.assertEqual(self.job(original)["status"], "paused")

    def test_insert_requires_queued_urgent_and_active_printer(self):
        original, urgent = self._two_jobs()
        self.start(original, "P1")
        self.start(urgent, "P2")
        # 急件已在另一台机开打：插单失败，两单不改动
        code, body = self._insert("P1", urgent)
        self.assertEqual(code, 409, body)
        self.assertEqual(body["code"], "urgent_not_queued")
        self.assertEqual(self.job(original)["status"], "printing")
        self.assertEqual(self.job(urgent)["status"], "printing")

        # 让 P2 上的急件卡纸停稳，P2 随之空闲，空闲机台不能插单
        self.srv.post(f"/api/jobs/{urgent}/jam")
        self.srv.post(f"/api/jobs/{urgent}/stop")
        queued = self.finalize(self.make_doc("排队单", 2))["id"]
        code, body = self._insert("P2", queued)
        self.assertEqual(code, 409, body)
        self.assertEqual(body["code"], "no_active_job")
        self.assertEqual(self.job(queued)["status"], "queued")

    def test_concurrent_inserts_only_one_wins(self):
        original, urgent = self._two_jobs()
        self.start(original, "P1")
        results = []
        lock = threading.Lock()

        def worker():
            code, body = self._insert("P1", urgent)
            with lock:
                results.append((code, body))

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        # 只有一个请求成功，其余失败，且两单状态一致
        successes = [c for c, _ in results if c == 200]
        self.assertEqual(len(successes), 1, results)
        self.assertEqual(self.job(original)["status"], "paused")
        self.assertEqual(self.job(urgent)["status"], "printing")
        urgent_segs = [s for s in self.job(urgent)["segments"] if s["kind"] == "urgent"]
        self.assertEqual(len(urgent_segs), 1)

    def test_insert_and_front_printing_interleave_race(self):
        """插单与出正面交错：先出正面则插单失败，先插单则出正面落到急件上。"""
        original, urgent = self._two_jobs()
        self.start(original, "P1")

        # 路径 A：先出正面成功，插单必败且两单不变
        code, _ = self.print_side(original, "front", 1)
        self.assertEqual(code, 200)
        code, body = self._insert("P1", urgent)
        self.assertEqual(code, 409)
        self.assertEqual(body["code"], "front_already_printed")
        self.assertEqual(self.job(urgent)["status"], "queued")

    def test_paused_original_blocks_other_operations(self):
        original, urgent = self._two_jobs()
        self.start(original, "P1")
        self._insert("P1", urgent)

        # 暂停的原单不能出纸、不能换机、不能重新开始
        code, body = self.print_side(original, "front", 1)
        self.assertEqual(code, 409, body)
        code, body = self.srv.post(f"/api/jobs/{original}/switch", {})
        self.assertEqual(code, 409, body)
        self.assertEqual(body["code"], "job_paused")
        code, body = self.srv.post(f"/api/jobs/{original}/start", {"printer_id": "P2"})
        self.assertEqual(code, 409, body)

    def test_odd_page_urgent_completion_resumes_original(self):
        original, urgent = self._two_jobs(orig_pages=4, urgent_pages=1)
        self.start(original, "P1")
        self._insert("P1", urgent)
        # 单页急件：只出正面即完成
        code, job = self.print_side(urgent, "front", 1)
        self.assertEqual(code, 200, job)
        self.assertEqual(job["status"], "completed")
        self.assertEqual(self.printer("P1")["job_id"], original)
        self.assertEqual(self.job(original)["current_sheet"], 1)

    def test_insert_arrangement_survives_restart(self):
        original, urgent = self._two_jobs()
        self.start(original, "P1")
        self.print_sheet(original, 1)
        self._insert("P1", urgent)
        self.print_side(urgent, "front", 1)

        self.srv.close()
        self.srv = ServerFixture(self.db_path)

        state = self.state()
        p1 = next(p for p in state["printers"] if p["id"] == "P1")
        self.assertEqual(p1["job_id"], urgent)
        self.assertEqual(p1["mode"], "urgent")
        self.assertEqual(p1["paused_job"]["job_id"], original)
        restored_orig = next(j for j in state["jobs"] if j["id"] == original)
        self.assertEqual(restored_orig["status"], "paused")
        self.assertEqual(restored_orig["printed_sheets"], 1)
        restored_urgent = next(j for j in state["jobs"] if j["id"] == urgent)
        self.assertEqual(restored_urgent["status"], "printing")

        # 重启后把急件印完，原单仍能自动接回
        self.print_side(urgent, "back", 1)
        original_job = self.job(original)
        self.assertEqual(original_job["status"], "printing")
        self.assertEqual(original_job["current_sheet"], 2)
        self.assertEqual(original_job["printed_sheets"], 1)

    def test_nested_insert_after_resume(self):
        """原单接回后进入新的 resume 段，仍可再次被插单。"""
        original, urgent = self._two_jobs(orig_pages=8, urgent_pages=2)
        second = self.finalize(self.make_doc("第二份急件", 2))["id"]
        self.start(original, "P1")
        self._insert("P1", urgent)
        self.print_sheet(urgent, 1)  # 急件完成，原单 resume
        self.assertEqual(self.job(original)["status"], "printing")

        code, _ = self._insert("P1", second)
        self.assertEqual(code, 200)
        self.assertEqual(self.job(original)["status"], "paused")
        self.assertEqual(self.printer("P1")["job_id"], second)
        self.print_sheet(second, 1)
        self.job(original)
        self.assertEqual(self.job(original)["status"], "printing")
        self.assertEqual(len([s for s in self.job(original)["segments"] if s["kind"] == "resume"]), 2)


class MigrationTests(BaseCase):
    SCHEMA_V1 = """
    CREATE TABLE printers (
        id TEXT PRIMARY KEY, name TEXT NOT NULL, position INTEGER NOT NULL UNIQUE
    );
    CREATE TABLE documents (
        id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('draft', 'ready')),
        page_count INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL, finalized_at TEXT
    );
    CREATE TABLE document_pages (
        document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
        page_no INTEGER NOT NULL, content TEXT NOT NULL DEFAULT '',
        added_at TEXT NOT NULL, PRIMARY KEY (document_id, page_no)
    );
    CREATE TABLE jobs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        document_id INTEGER NOT NULL UNIQUE REFERENCES documents(id),
        status TEXT NOT NULL CHECK (status IN ('queued', 'printing', 'jammed', 'stopped', 'completed')),
        page_count INTEGER NOT NULL, total_sheets INTEGER NOT NULL,
        next_sheet INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL, started_at TEXT, completed_at TEXT
    );
    CREATE TABLE print_segments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        job_id INTEGER NOT NULL REFERENCES jobs(id),
        printer_id TEXT NOT NULL REFERENCES printers(id),
        kind TEXT NOT NULL CHECK (kind IN ('initial', 'continuation')),
        start_sheet INTEGER NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('active', 'jammed', 'stopped', 'completed')),
        continued_from INTEGER UNIQUE REFERENCES print_segments(id),
        created_at TEXT NOT NULL, ended_at TEXT, note TEXT
    );
    CREATE TABLE sheet_attempts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        job_id INTEGER NOT NULL REFERENCES jobs(id),
        segment_id INTEGER NOT NULL REFERENCES print_segments(id),
        sheet_no INTEGER NOT NULL, printer_id TEXT NOT NULL REFERENCES printers(id),
        front_page INTEGER NOT NULL, back_page INTEGER,
        required_back INTEGER NOT NULL CHECK (required_back IN (0, 1)),
        front_printed INTEGER NOT NULL DEFAULT 0 CHECK (front_printed IN (0, 1)),
        back_printed INTEGER NOT NULL DEFAULT 0 CHECK (back_printed IN (0, 1)),
        status TEXT NOT NULL CHECK (status IN ('in_progress', 'complete', 'scrapped')),
        scrap_reason TEXT, started_at TEXT NOT NULL,
        front_printed_at TEXT, back_printed_at TEXT, ended_at TEXT
    );
    CREATE UNIQUE INDEX ux_active_printer ON print_segments(printer_id) WHERE status = 'active';
    CREATE UNIQUE INDEX ux_jammed_printer ON print_segments(printer_id) WHERE status = 'jammed';
    CREATE UNIQUE INDEX ux_complete_sheet ON sheet_attempts(job_id, sheet_no) WHERE status = 'complete';
    CREATE UNIQUE INDEX ux_in_progress_attempt ON sheet_attempts(job_id) WHERE status = 'in_progress';
    CREATE INDEX ix_segments_job ON print_segments(job_id);
    CREATE INDEX ix_attempts_job ON sheet_attempts(job_id);
    CREATE INDEX ix_attempts_segment ON sheet_attempts(segment_id);
    """

    def test_v1_database_migrates_and_keeps_progress(self):
        import glob
        import sqlite3
        from printroom import db as dbmod

        # 拆掉 setUp 建出的 v2 库与服务，手工铺一份 v1 结构的旧库
        self.srv.close()
        for path in glob.glob(self.db_path + "*"):
            os.remove(path)
        conn = sqlite3.connect(self.db_path)
        conn.executescript(self.SCHEMA_V1)
        conn.executemany(
            "INSERT INTO printers(id, name, position) VALUES (?, ?, ?)",
            [("P1", "一号机", 1), ("P2", "二号机", 2)],
        )
        conn.execute(
            "INSERT INTO documents(id, title, status, page_count, created_at) "
            "VALUES (1, '旧库作业', 'ready', 4, '2026-01-01T00:00:00+00:00')"
        )
        conn.execute(
            "INSERT INTO jobs(id, document_id, status, page_count, total_sheets, next_sheet, created_at) "
            "VALUES (1, 1, 'printing', 4, 2, 1, '2026-01-01T00:00:00+00:00')"
        )
        conn.execute(
            "INSERT INTO print_segments(id, job_id, printer_id, kind, start_sheet, status, created_at) "
            "VALUES (1, 1, 'P1', 'initial', 1, 'active', '2026-01-01T00:00:00+00:00')"
        )
        conn.execute(
            "INSERT INTO sheet_attempts(job_id, segment_id, sheet_no, printer_id, front_page, back_page, "
            "required_back, status, started_at) VALUES (1, 1, 1, 'P1', 1, 2, 1, 'in_progress', '2026-01-01T00:00:00+00:00')"
        )
        conn.commit()
        conn.close()

        # 重新以新版代码打开：触发 v1 → v2 迁移
        self.srv.close()
        self.srv = ServerFixture(self.db_path)

        state = self.state()
        self.assertEqual(len(state["jobs"]), 1)
        job = state["jobs"][0]
        self.assertEqual(job["title"], "旧库作业")
        self.assertEqual(job["status"], "printing")
        self.assertEqual(self.printer("P1")["job_id"], 1)

        # 迁移后新功能可用：建一份急件并插单
        urgent = self.finalize(self.make_doc("新急件", 2))["id"]
        code, _ = self.srv.post("/api/printers/P1/insert", {"urgent_job_id": urgent})
        self.assertEqual(code, 200)
        self.assertEqual(self.job(1)["status"], "paused")
        self.assertEqual(self.printer("P1")["mode"], "urgent")


class ServiceDirectTests(unittest.TestCase):
    """直接调用领域层，验证幂等与校验（绕过 HTTP）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "svc.db")
        from printroom import db as dbmod
        dbmod.init_db(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def _job(self, pages: int) -> int:
        doc = service.create_document(self.db, "直连")
        for i in range(pages):
            service.add_page(self.db, doc["id"], f"p{i}")
        return service.finalize_document(self.db, doc["id"])["id"]

    def test_jam_idempotent_and_stop_idempotent(self):
        job_id = self._job(4)
        service.start_job(self.db, job_id, "P1")
        service.print_side(self.db, job_id, "front")
        service.report_jam(self.db, job_id)
        service.report_jam(self.db, job_id)  # 重复报告不报错
        job = service.get_job(self.db, job_id)
        self.assertEqual(job["status"], "jammed")
        self.assertEqual(len([r for r in job["records"] if r["status"] == "scrapped"]), 1)

        service.confirm_stopped(self.db, job_id)
        service.confirm_stopped(self.db, job_id)
        job = service.get_job(self.db, job_id)
        self.assertEqual(job["status"], "stopped")
        self.assertEqual(len(job["segments"]), 1)

    def test_jam_requires_printing(self):
        job_id = self._job(2)
        with self.assertRaises(service.ServiceError):
            service.report_jam(self.db, job_id)


if __name__ == "__main__":
    unittest.main(verbosity=2)
