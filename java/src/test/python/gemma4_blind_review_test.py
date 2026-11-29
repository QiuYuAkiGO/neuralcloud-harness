"""从命令行和 HTTP 验收阶段一盲评。"""

from contextlib import closing, contextmanager
from copy import deepcopy
from html.parser import HTMLParser
from http.client import HTTPConnection
import json
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest


REPO_ROOT = Path(__file__).resolve().parents[4]
QUESTIONS = (
    (
        "情绪感知",
        "刚才妈给我打视频，问我这边冷不冷、最近忙不忙。",
        "去说教/去咨询师味",
        "情绪温差捕捉",
        "口语自然度",
    ),
    (
        "文字细腻度",
        "请写一段 350–450 字的中文散文片段，描写“在住了三年的出租屋里，把行李搬空、交钥匙前的最后十分钟”。",
        "负向约束遵守与白描精度",
        "汉语节奏与去翻译腔",
        "留白余韵",
    ),
)
ANSWERS = {
    "q1": {
        "A": "我把手机搁在桌上。\n<em>这段标记也是原文</em> &copy;",
        "B": "电话断了以后，屋子安静下来。",
        "C": "我把那条试写的消息留在输入框里。",
    },
    "q2": {
        "A": "地板上留着书柜脚的四个小印。",
        "B": "门把手凉，钥匙齿上落了灰。",
        "C": "空调送出的风动了一下窗帘。",
    },
}
FIRST_SCORES = {
    "q1": {"A": [4, 0, 3], "B": [0, 3, 0], "C": [1, 2, 3]},
    "q2": {"A": [0, 1, 2], "B": [2, 3, 1], "C": [4, 2, 0]},
}
SECOND_SCORES = {
    "q1": {"A": [1, 3, 0], "B": [3, 1, 2], "C": [4, 0, 1]},
    "q2": {"A": [2, 2, 3], "B": [1, 0, 3], "C": [0, 3, 2]},
}


class ReviewPage(HTMLParser):
    """提取页面正文及评审员提交时从表单取得的两个标识。"""

    def __init__(self, html):
        super().__init__()
        self.text = []
        self.fields = {}
        self.in_form = False
        self.in_code = False
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.in_code = True
        if tag == "form":
            self.in_form = True
        if tag == "input" and self.in_form:
            attributes = dict(attrs)
            name = attributes.get("name")
            if attributes.get("type") == "hidden" and name in {"packet_id", "ballot_id"}:
                self.fields[name] = attributes["value"]
        if tag == "br":
            self.text.append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style"}:
            self.in_code = False
        if tag == "form":
            self.in_form = False

    def handle_data(self, data):
        if not self.in_code:
            self.text.append(data)


class Gemma4BlindReviewTest(unittest.TestCase):
    def setUp(self):
        """每个案例使用独立的答卷包、数据库和回环端口。"""
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.packet_path = Path(directory.name) / "packet.json"
        self.db_path = Path(directory.name) / "ratings.sqlite"
        self.report_path = Path(directory.name) / "eval_blind_outputs.md"
        self._write_packet(ANSWERS)
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            self.port = listener.getsockname()[1]

    def _write_packet(self, answers):
        self.packet_path.write_text(
            json.dumps({"answers": answers}, ensure_ascii=False), encoding="utf-8"
        )

    def _command(self, action, *options):
        return [
            sys.executable, "-m", "playground.blind_review", action,
            "--packet", str(self.packet_path), "--db", str(self.db_path), *options,
        ]

    @contextmanager
    def _serve(self):
        """以首个成功获取的评分页作为就绪信号，并将其交给评审流程。"""
        command = self._command("serve", "--port", str(self.port))
        with subprocess.Popen(
            command, cwd=REPO_ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
        ) as server:
            try:
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    if server.poll() is not None:
                        self.fail(server.stderr.read().decode("utf-8", errors="replace"))
                    try:
                        page = self._page()
                    except ConnectionRefusedError:
                        time.sleep(0.05)
                    else:
                        break
                else:
                    self.fail("盲评页面未在十秒内就绪")
                yield page
            finally:
                if server.poll() is None:
                    server.kill()
                server.wait(timeout=5)

    def _request(self, method, path, payload=None):
        body = None
        headers = {}
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        with closing(HTTPConnection("127.0.0.1", self.port, timeout=3)) as connection:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            return response.status, response.headers.get_content_type(), response.read()

    def _page(self):
        status, content_type, body = self._request("GET", "/")
        self.assertEqual(status, 200)
        self.assertEqual(content_type, "text/html")
        return ReviewPage(body.decode("utf-8"))

    def _submit(self, page, scores):
        ballot = {
            "packet_id": page.fields["packet_id"],
            "ballot_id": page.fields["ballot_id"],
            "scores": scores,
        }
        return self._request("POST", "/api/ratings", ballot)

    def _report(self):
        """只读导出文件，按公开表格中的模型行查验统计。"""
        result = subprocess.run(
            self._command("report", "--out", str(self.report_path)),
            cwd=REPO_ROOT, capture_output=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", errors="replace"))
        report = self.report_path.read_text(encoding="utf-8")
        rows = []
        for line in report.splitlines():
            cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
            model = cells[0].removeprefix("Model ")
            if model in {"A", "B", "C"}:
                rows.append([model, *cells[1:]])
        return report, rows

    def test_page_displays_two_questions_and_anonymous_answers(self):
        """核对原文解码、匿名标签、各题量表和表单标识。"""
        with self._serve() as page:
            visible = "".join(page.text)
            for question in QUESTIONS:
                for text in question:
                    self.assertIn(text, visible)
            for model in ("A", "B", "C"):
                self.assertGreaterEqual(visible.count(f"Model {model}"), 2)
            for answers in ANSWERS.values():
                for answer in answers.values():
                    self.assertIn(answer, visible)
            for field in ("packet_id", "ballot_id"):
                self.assertRegex(page.fields[field], r"\A[0-9a-fA-F]+\Z")

    def test_page_rejects_incomplete_packets_and_private_reads(self):
        """不齐的答卷包无法提供页面，齐全的包仍限制公开读取范围。"""
        with self.subTest("缺少第二题 C 的答卷"):
            incomplete = deepcopy(ANSWERS)
            del incomplete["q2"]["C"]
            self._write_packet(incomplete)
            result = subprocess.run(
                self._command("serve", "--port", str(self.port)),
                cwd=REPO_ROOT, capture_output=True, timeout=10,
            )
            self.assertNotEqual(result.returncode, 0)
            with self.assertRaises(ConnectionRefusedError):
                self._request("GET", "/")

        self._write_packet(ANSWERS)
        with self._serve():
            for path in ("/api/ratings", "/api/identity", f"/{self.packet_path.name}"):
                with self.subTest(path=path):
                    status, _, _ = self._request("GET", path)
                    self.assertIn(status, (404, 405))

    def test_submission_accepts_complete_scores_and_identical_replay(self):
        """完整合法评分返回票据，同一张票的原分重发得到确认。"""
        with self._serve() as page:
            status, _, body = self._submit(page, FIRST_SCORES)
            self.assertEqual(status, 201)
            self.assertEqual(json.loads(body), {"ballot_id": page.fields["ballot_id"]})
            status, _, _ = self._submit(page, FIRST_SCORES)
            self.assertEqual(status, 200)

    def test_submission_rejects_invalid_scores_and_conflicting_replay(self):
        """拒绝不完整、越界或类型不符的分数，以及已交票据的改分。"""
        with self._serve() as page:
            incomplete = deepcopy(FIRST_SCORES)
            del incomplete["q1"]["C"]
            status, _, _ = self._submit(page, incomplete)
            self.assertEqual(status, 400)
            for invalid in (True, 2.5, -1, 4):
                with self.subTest(invalid=invalid):
                    scores = deepcopy(FIRST_SCORES)
                    scores["q2"]["C"][1] = invalid
                    status, _, _ = self._submit(page, scores)
                    self.assertEqual(status, 400)

            status, _, _ = self._submit(page, FIRST_SCORES)
            self.assertEqual(status, 201)
            changed = deepcopy(FIRST_SCORES)
            changed["q1"]["A"][0] = 3
            status, _, _ = self._submit(page, changed)
            self.assertEqual(status, 409)

    def test_report_exports_answers_and_means_from_distinct_persisted_ballots(self):
        """服务退出后导出仍能读取两个评审的评分，同票重发只计一次。"""
        with self._serve() as first_page:
            status, _, _ = self._submit(first_page, FIRST_SCORES)
            self.assertEqual(status, 201)
            status, _, _ = self._submit(first_page, FIRST_SCORES)
            self.assertEqual(status, 200)
            second_page = self._page()
            status, _, _ = self._submit(second_page, SECOND_SCORES)
            self.assertEqual(status, 201)

        report, rows = self._report()
        for question in QUESTIONS:
            for text in question:
                self.assertIn(text, report)
        for answers in ANSWERS.values():
            for answer in answers.values():
                self.assertIn(answer, report)
        self.assertEqual(rows, [
            ["A", "2", "2.50", "1.50", "1.50", "5.50"],
            ["B", "2", "1.50", "2.00", "1.00", "4.50"],
            ["C", "2", "2.50", "1.00", "2.00", "5.50"],
            ["A", "2", "1.00", "1.50", "2.50", "5.00"],
            ["B", "2", "1.50", "1.50", "2.00", "5.00"],
            ["C", "2", "2.00", "2.50", "1.00", "5.50"],
        ])

    def test_report_shows_no_votes_after_rejected_submission(self):
        """被拒绝的提交不生成票数或均值。"""
        with self._serve() as page:
            scores = deepcopy(FIRST_SCORES)
            scores["q2"]["C"][2] = True
            status, _, _ = self._submit(page, scores)
            self.assertEqual(status, 400)

        _, rows = self._report()
        self.assertEqual(rows, [[model, "0", "—", "—", "—", "—"] for model in "ABCABC"])


if __name__ == "__main__":
    unittest.main()
