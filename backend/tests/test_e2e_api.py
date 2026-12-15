"""LZU-ASK Agent 全链路端到端集成测试（自动拉起 uvicorn 真实服务测试全部 REST + SSE + Agent 工具链）"""

import json
import os
import subprocess
import sys
import time

import httpx


def parse_sse_events(raw_text: str) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    for block in raw_text.split("\n\n"):
        block = block.strip()
        if not block or block.startswith(":"):
            continue
        event_name = "message"
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("event:"):
                event_name = line[len("event:") :].strip()
            elif line.startswith("data:"):
                data_lines.append(line[len("data:") :].strip())
        if data_lines:
            events.append((event_name, json.loads("\n".join(data_lines))))
    return events


def wait_server_ready(base_url: str, timeout: float = 25.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            r = httpx.get(f"{base_url}/healthz", timeout=2.0)
            if r.status_code == 200:
                return
        except Exception:
            pass
        time.sleep(0.5)
    raise RuntimeError(f"后端未在 {timeout}s 内启动就绪: {base_url}")


def run_checks(base_url: str) -> None:
    with httpx.Client(base_url=base_url, timeout=90.0) as client:
        # 1. 探针
        r = client.get("/healthz")
        assert r.status_code == 200, r.text
        r = client.get("/readyz")
        assert r.status_code == 200, r.text
        print("[PASS] /healthz & /readyz:", r.json())

        # 2. 登录方式 & 密码登录（Cookie 鉴权持久化在 PostgreSQL）
        r = client.get("/api/v1/auth/methods")
        assert r.status_code == 200 and r.json()["data"]["password"] is True
        r = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": os.environ["ADMIN_PASSWORD"]},
        )
        assert r.status_code == 200, r.text
        user = r.json()["data"]
        print("[PASS] login:", user)

        # 3. 学院与教师目录
        r = client.get("/api/v1/colleges")
        assert r.status_code == 200
        colleges = r.json()["data"]["items"]
        assert len(colleges) == 11, colleges
        r = client.get("/api/v1/teachers", params={"page": 1, "page_size": 5})
        assert r.status_code == 200
        page_data = r.json()["data"]
        assert page_data["total"] == 1207
        first_tid = page_data["items"][0]["teacher_id"]
        r = client.get(f"/api/v1/teachers/{first_tid}")
        assert r.status_code == 200
        print(f"[PASS] colleges={len(colleges)}, teachers_total={page_data['total']}")

        # 4. 会话创建
        r = client.post("/api/v1/conversations", json={"title": ""})
        assert r.status_code == 200, r.text
        conv_id = r.json()["data"]["conversation_id"]
        print("[PASS] create conversation:", conv_id)

        # 5. 附件上传与后台解析（TXT 秒解 + Milvus 标量隔离索引）
        sample_resume = (
            "个人简历：张三，兰州大学本科生，熟悉 Python、PyTorch、机器人SLAM与机器学习，"
            "希望申请兰州大学人工智能学院硕士导师。"
        ).encode("utf-8")
        r = client.post(
            "/api/v1/attachments",
            files={"file": ("resume.txt", sample_resume, "text/plain")},
            data={"conversation_id": conv_id},
        )
        assert r.status_code == 200, r.text
        att_id = r.json()["data"]["attachment_id"]
        st = None
        for _ in range(40):
            st = client.get(f"/api/v1/attachments/{att_id}").json()["data"]
            if st["ready"]:
                break
            assert st["status"] != "failed", st
            time.sleep(0.5)
        assert st and st["ready"] is True, st
        print("[PASS] attachment uploaded & indexed:", st)

        # 6. 问答测试 A：寒暄直出
        r = client.post(
            "/api/v1/ask",
            json={"question": "你好", "conversation_id": conv_id},
        )
        assert r.status_code == 200
        evts = parse_sse_events(r.text)
        done_evt = [p for name, p in evts if name == "done"][0]
        assert done_evt["route"] == "general" and done_evt["status"] == "answered"
        print("[PASS] ask greeting:", done_evt["answer"][:50])

        # 7. 问答测试 B：自主 Tool Calling + 自研 Milvus RRF 检索 + Verifier 引用校验
        r = client.post(
            "/api/v1/ask",
            json={
                "question": "请结合我上传的简历，推荐两位兰州大学人工智能学院做机器学习或相关方向的老师，并给出依据。",
                "conversation_id": conv_id,
                "attachment_ids": [att_id],
            },
        )
        assert r.status_code == 200, r.text
        evts = parse_sse_events(r.text)
        done_evts = [p for name, p in evts if name == "done"]
        assert done_evts, f"No done event in SSE: {evts}"
        done = done_evts[0]
        assert done["route"] == "rag", done
        assert done["status"] == "answered", done
        assert len(done["citations"]) >= 1, done
        assert len(done["teacher_ids"]) >= 1, done
        print(
            f"[PASS] ask academic_advisor+attachment: "
            f"teachers={done['teacher_ids']}, citations={len(done['citations'])}"
        )
        print("Answer preview:", done["answer"][:220].replace("\n", " "))

        # 8. 验证会话详情落库 & 清理测试会话
        r = client.get(f"/api/v1/conversations/{conv_id}")
        assert r.status_code == 200
        detail = r.json()["data"]
        assert detail["turn_count"] == 2
        r = client.delete(f"/api/v1/conversations/{conv_id}")
        assert r.status_code == 204
        print("[PASS] conversation persisted & deleted cleanly!")

    print("\nALL E2E CHECKS PASSED! ✅")


def main() -> None:
    external_url = os.environ.get("LZU_TEST_BASE_URL")
    if external_url:
        run_checks(external_url)
        return

    port = 18080
    base_url = f"http://127.0.0.1:{port}"
    loop_arg = "asyncio:SelectorEventLoop" if sys.platform == "win32" else "auto"
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--loop",
            loop_arg,
        ],
    )
    try:
        wait_server_ready(base_url)
        run_checks(base_url)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()


if __name__ == "__main__":
    main()
