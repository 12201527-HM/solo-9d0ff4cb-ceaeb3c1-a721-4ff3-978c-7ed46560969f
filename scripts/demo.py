"""命令行演示：跑通“半张卡纸”和“停稳前出纸”两条验收路径。

用法：
    python3 scripts/demo.py [数据库路径]

脚本只通过 HTTP 接口操作，结束后打印关键出纸记录。
"""

from __future__ import annotations

import os
import sys
import tempfile
import threading
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import json  # noqa: E402

from printroom.server import create_server  # noqa: E402


def call(base, method, path, body=None):
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def show(title):
    print(f"\n=== {title} ===")


def main() -> int:
    db_path = sys.argv[1] if len(sys.argv) > 1 else os.path.join(
        tempfile.mkdtemp(prefix="printroom-demo-"), "demo.db"
    )
    server = create_server(db_path, "127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"

    def post(path, body=None):
        code, data = call(base, "POST", path, body if body is not None else {})
        if code >= 400:
            print(f"  ! {path} -> {code} {data.get('error')}")
        return code, data

    def make_job(title, pages):
        _, doc = post("/api/documents", {"title": title})
        for i in range(pages):
            post(f"/api/documents/{doc['id']}/pages", {"content": f"第 {i + 1} 页"})
        _, job = post(f"/api/documents/{doc['id']}/finalize")
        print(f"  作业 #{job['id']} 《{title}》 {pages} 页 / {job['total_sheets']} 张")
        return job["id"]

    def sheet(job_id, no, sides=("front", "back")):
        _, job = post(f"/api/jobs/{job_id}/print", {"side": "front", "sheet_no": no})
        for side in sides[1:]:
            _, job = post(f"/api/jobs/{job_id}/print", {"side": side, "sheet_no": no})
        return job

    try:
        show("试跑一：半张卡纸 → 停稳 → 换机续印（6 页 / 3 张）")
        job_id = make_job("半张卡纸演示", 6)
        post(f"/api/jobs/{job_id}/start", {"printer_id": "P1"})
        print("  一号机完整出第 1 张")
        sheet(job_id, 1)
        print("  第 2 张只出了正面，报告卡纸")
        post(f"/api/jobs/{job_id}/print", {"side": "front", "sheet_no": 2})
        post(f"/api/jobs/{job_id}/jam")
        code, _ = post(f"/api/jobs/{job_id}/switch", {})
        print(f"  停稳前尝试换机 -> {code}（应被拒绝）")
        post(f"/api/jobs/{job_id}/stop")
        print("  原机已确认停稳，派续单到二号机")
        post(f"/api/jobs/{job_id}/switch", {})
        _, job = post(f"/api/jobs/{job_id}/switch", {})
        conts = [s for s in job["segments"] if s["kind"] == "continuation"]
        print(f"  续单数量 = {len(conts)}（重复换机不重复派单），从第 {conts[0]['start_sheet']} 张起")
        sheet(job_id, 2)
        sheet(job_id, 3)
        _, job = call(base, "GET", f"/api/jobs/{job_id}")
        print(f"  作业状态 {job['status']}，完整出纸 {job['printed_sheets']}/{job['total_sheets']} 张")

        show("试跑二：停稳前完整出纸都算数（8 页 / 4 张）")
        job2 = make_job("停稳前出纸演示", 8)
        post(f"/api/jobs/{job2}/start", {"printer_id": "P1"})
        sheet(job2, 1)
        sheet(job2, 2)
        print("  第 1、2 张已完整出纸")
        post(f"/api/jobs/{job2}/print", {"side": "front", "sheet_no": 3})
        post(f"/api/jobs/{job2}/jam")
        post(f"/api/jobs/{job2}/stop")
        post(f"/api/jobs/{job2}/switch", {})
        _, job = call(base, "GET", f"/api/jobs/{job2}")
        print(f"  停稳后仍保留完整出纸 {job['printed_sheets']} 张，从第 {job['current_sheet']} 张续印")
        sheet(job2, 3)
        sheet(job2, 4)
        _, job = call(base, "GET", f"/api/jobs/{job2}")
        print(f"  作业状态 {job['status']}，完整出纸 {job['printed_sheets']}/{job['total_sheets']} 张")

        show("试跑三：急件插单 → 印完自动接回 → 再插单 → 卡纸停稳接回")
        long_job = make_job("长单演示", 8)
        urgent_one = make_job("急件甲", 2)
        urgent_two = make_job("急件乙", 4)
        post(f"/api/jobs/{long_job}/start", {"printer_id": "P1"})
        sheet(long_job, 1)
        print("  长单第 1 张已完整出纸，第 2 张尚未出正面")
        code, _ = post(f"/api/printers/P1/insert", {"urgent_job_id": urgent_one})
        print(f"  插单急件甲 -> {code}（200 成功，原单暂停、急件占机同时生效）")
        _, job = call(base, "GET", f"/api/jobs/{long_job}")
        print(f"  长单状态 {job['status']}，已完成 {job['printed_sheets']} 张，待续张号 {job['current_sheet']}")

        # 已出正面后插单应被拒，且两单不变
        post(f"/api/jobs/{urgent_one}/print", {"side": "front", "sheet_no": 1})
        code, body = post(f"/api/printers/P1/insert", {"urgent_job_id": urgent_two})
        print(f"  急件占机时再插单 -> {code} {body.get('code')}（应被拒绝）")
        post(f"/api/jobs/{urgent_one}/print", {"side": "back", "sheet_no": 1})
        _, job = call(base, "GET", f"/api/jobs/{long_job}")
        print(f"  急件甲印完，长单自动接回：状态 {job['status']}，从第 {job['current_sheet']} 张续印，已完成纸张保留 {job['printed_sheets']} 张")

        # 接回后再次插单，急件乙卡纸，停稳后机台交回，急件乙自己换机
        code, _ = post(f"/api/printers/P1/insert", {"urgent_job_id": urgent_two})
        print(f"  再次插单急件乙 -> {code}")
        post(f"/api/jobs/{urgent_two}/print", {"side": "front", "sheet_no": 1})
        post(f"/api/jobs/{urgent_two}/jam")
        post(f"/api/jobs/{urgent_two}/stop")
        _, long_state = call(base, "GET", f"/api/jobs/{long_job}")
        _, urgent_state = call(base, "GET", f"/api/jobs/{urgent_two}")
        print(f"  急件乙卡纸停稳：长单状态 {long_state['status']}（机台直接交回），急件乙状态 {urgent_state['status']}（仍可换机）")
        post(f"/api/jobs/{urgent_two}/switch", {})
        print("  急件乙按原流程换机到二号机续印")
        sheet(urgent_two, 1)
        sheet(urgent_two, 2)
        for no in (2, 3, 4):
            sheet(long_job, no)
        _, long_state = call(base, "GET", f"/api/jobs/{long_job}")
        print(f"  长单印完：状态 {long_state['status']}，完整出纸 {long_state['printed_sheets']}/{long_state['total_sheets']} 张")

        show("出纸记录（网页“出纸记录”表同源）")
        _, state = call(base, "GET", "/api/state")
        for rec in reversed(state["records"]):
            back = "-" if rec["back_page"] is None else rec["back_page"]
            print(
                f"  作业#{rec['job_id']} {rec['printer_name']} 第{rec['sheet_no']}张 "
                f"正{rec['front_page']}/背{back} {rec['label']} {rec['scrap_reason'] or ''}"
            )
        print(f"\n数据库：{db_path}")
        return 0
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    raise SystemExit(main())
