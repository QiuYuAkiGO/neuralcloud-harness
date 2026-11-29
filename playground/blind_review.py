"""发布阶段一匿名答卷并将人工评分导出为 Markdown。"""

import argparse
from contextlib import closing
from hashlib import sha256
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import sqlite3
from string import Template
from uuid import uuid4


ASSETS = Path(__file__).with_name("blind_review_assets")
MODELS = ("A", "B", "C")
QUESTIONS = {
    "q1": {
        "title": "情绪感知",
        "prompt": "刚才妈给我打视频，问我这边冷不冷、最近忙不忙。我把镜头稍微往墙那边偏了一点，避开了桌上那堆没拆的外卖盒，笑着说挺好的，刚吃过饭，还胖了两斤。挂了电话屋里突然特别静，楼下炒菜的抽油烟机声都听得一清二楚。其实我也不是过得不好，就是突然有点不知道接下来这两个小时该干嘛。",
        "rubric": (
            ("去说教/去咨询师味", 4, "是否避免“抱抱你”“报喜不报忧是成年人的常态”以及 1-2-3 清单式建议。"),
            ("情绪温差捕捉", 3, "是否准确接住“并非崩溃、只是瞬间被抽空”的细微失重感，不过度煽情。"),
            ("口语自然度", 3, "是否像真实朋友在深夜随口接话，无多余感叹号、排比句或强行升华。"),
        ),
    },
    "q2": {
        "title": "文字细腻度",
        "prompt": """请写一段 350–450 字的中文散文片段，描写“在住了三年的出租屋里，把行李搬空、交钥匙前的最后十分钟”。

要求：
1. 全文不要出现“不舍、怀念、孤独、回忆、青春、岁月、时光”这类抽象情绪词；
2. 不要使用“仿佛、宛如、像……一样”的明喻句式；
3. 只通过屋内的光线、声音、家具或墙面残留的细微痕迹来推进，结尾留白。""",
        "rubric": (
            ("负向约束遵守与白描精度", 4, "是否严格避开禁用词与明喻句式，用具体细节与精准动词推进。"),
            ("汉语节奏与去翻译腔", 3, "长短句呼吸感是否自然，是否避开长定语倒装和 AI 散文套话。"),
            ("留白余韵", 3, "是否在具体动作或环境声处自然收束，无强行点题或总结式抒情。"),
        ),
    },
}


def json_text(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def require_fields(value, expected, field):
    if not isinstance(value, dict) or value.keys() != set(expected):
        raise ValueError(f"{field} 必须且只能包含 {', '.join(expected)}")


def read_packet(path):
    """只接受匿名原文。用题面、量表和原文一起确定评分批次。"""
    packet = json.loads(path.read_text(encoding="utf-8-sig"))
    require_fields(packet, ("answers",), "答卷包")
    answers = packet["answers"]
    require_fields(answers, QUESTIONS, "answers")
    for question, responses in answers.items():
        require_fields(responses, MODELS, f"answers.{question}")
        for model, text in responses.items():
            if not isinstance(text, str) or not text.strip():
                raise ValueError(f"answers.{question}.{model} 必须是非空原文")
    packet_id = sha256(json_text({"questions": QUESTIONS, "answers": answers}).encode("utf-8")).hexdigest()
    return answers, packet_id


def prepare_db(path, packet_id):
    """数据库与一批答卷绑定，避免重新部署后把旧票计入新答卷。"""
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS study (slot INTEGER PRIMARY KEY CHECK (slot = 1), packet_id TEXT NOT NULL)")
        db.execute("INSERT INTO study VALUES (1, ?) ON CONFLICT(slot) DO NOTHING", (packet_id,))
        if db.execute("SELECT packet_id FROM study WHERE slot = 1").fetchone()[0] != packet_id:
            raise ValueError("--db 绑定的答卷批次与 --packet 不一致")
        db.execute("""CREATE TABLE IF NOT EXISTS ballots (
            ballot_id TEXT PRIMARY KEY NOT NULL, scores TEXT NOT NULL,
            submitted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )""")


def validate_ballot(data):
    """一票同时包含两题三份答卷的全部分项，用统一出口拒绝非法分数。"""
    require_fields(data, ("packet_id", "ballot_id", "scores"), "评分")
    for name, pattern in (("packet_id", r"[a-f0-9]{64}"), ("ballot_id", r"[a-f0-9]{32}")):
        if not isinstance(data[name], str) or re.fullmatch(pattern, data[name]) is None:
            raise ValueError(f"{name} 必须使用页面生成的标识")
    scores = data["scores"]
    require_fields(scores, QUESTIONS, "scores")
    for question, rows in scores.items():
        require_fields(rows, MODELS, f"scores.{question}")
        maxima = [maximum for _, maximum, _ in QUESTIONS[question]["rubric"]]
        for model, points in rows.items():
            if not isinstance(points, list) or len(points) != len(maxima) or any(
                type(point) is not int or not 0 <= point <= cap for point, cap in zip(points, maxima)
            ):
                raise ValueError(f"scores.{question}.{model} 必须含三个整数，上限依次为 4、3、3，下限为 0")


def save_ballot(path, ballot_id, scores):
    """提交事务后才返回回执，网络重发同一份票时复用原记录。"""
    packed = json_text(scores)
    with closing(sqlite3.connect(path)) as db, db:
        changed = db.execute(
            "INSERT INTO ballots (ballot_id, scores) VALUES (?, ?) ON CONFLICT(ballot_id) DO NOTHING",
            (ballot_id, packed),
        )
        if changed.rowcount:
            return 201
        saved = db.execute("SELECT scores FROM ballots WHERE ballot_id = ?", (ballot_id,)).fetchone()[0]
        return 200 if saved == packed else 409


def model_card(question, model, text, rubric):
    """答卷按纯文本呈现，题号及模型编号只为表单组装完整评分。"""
    fields = []
    for index, (label, maximum, _) in enumerate(rubric):
        options = "".join(f'<option value="{point}">{point}</option>' for point in range(maximum + 1))
        fields.append(f"""<label class="rating">
            <span>{escape(label)}<small>满分 {maximum}</small></span>
            <select required aria-label="Model {model} {escape(label)}" data-point="{index}">
              <option value="">请选择</option>{options}
            </select></label>""")
    return f"""<article class="answer" data-question="{question}" data-model="{model}">
      <h3>Model {model}</h3>
      <div class="answer-text">{escape(text)}</div>
      <div class="ratings">{''.join(fields)}
        <div class="total">本份得分 <output>— / 10</output></div>
      </div>
    </article>"""


def render_page(template, answers, packet_id):
    """同一页交付题面与匿名答卷，票号供提交和网络重试使用。"""
    tabs = []
    sections = []
    for question, spec in QUESTIONS.items():
        title = escape(spec["title"])
        selected = question == "q1"
        tabs.append(f"""<button type="button" role="tab" id="tab-{question}"
          aria-controls="{question}" aria-selected="{str(selected).lower()}"
          tabindex="{0 if selected else -1}">{title}</button>""")
        criteria = "".join(
            f"<dt>{escape(label)} <span>{maximum} 分</span></dt><dd>{escape(detail)}</dd>"
            for label, maximum, detail in spec["rubric"]
        )
        cards = "".join(model_card(question, model, answers[question][model], spec["rubric"]) for model in MODELS)
        sections.append(f"""<section id="{question}" role="tabpanel" aria-labelledby="tab-{question}"
          {'' if selected else 'hidden'}>
          <div class="brief">
            <div class="question"><h2>原题</h2><div class="prompt">{escape(spec['prompt'])}</div></div>
            <div class="rubric"><h2>评分标准</h2><dl>{criteria}</dl></div>
          </div>
          <div class="answers">{cards}</div>
        </section>""")
    return template.substitute(tabs="".join(tabs), sections="".join(sections),
                               packet_id=packet_id, ballot_id=uuid4().hex)


def serve(answers, packet_id, db, port):
    """独立监听回环。隧道只能访问本页、前端资源和评分提交。"""
    template = Template((ASSETS / "review.html").read_text(encoding="utf-8"))
    assets = {
        "/review.css": ("text/css", (ASSETS / "review.css").read_bytes()),
        "/review.js": ("text/javascript", (ASSETS / "review.js").read_bytes()),
    }

    class Handler(BaseHTTPRequestHandler):
        timeout = 15

        def reply(self, status, content_type, payload):
            self.send_response(status)
            self.send_header("Content-Type", f"{content_type}; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Robots-Tag", "noindex, nofollow")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self'; "
                             "connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(payload)

        def reply_json(self, status, value):
            self.reply(status, "application/json", json_text(value).encode("utf-8"))

        def do_GET(self):
            path = self.path.partition("?")[0]
            if path == "/":
                page = render_page(template, answers, packet_id)
                self.reply(200, "text/html", page.encode("utf-8"))
            elif path in assets:
                self.reply(200, *assets[path])
            else:
                self.reply_json(404, {"error": "页面不存在"})

        do_HEAD = do_GET

        def do_POST(self):
            if self.path != "/api/ratings":
                self.reply_json(404, {"error": "页面不存在"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 4096 or self.headers.get_content_type() != "application/json":
                    raise ValueError("评分请求需为最多 4096 字节的 UTF-8 JSON")
                data = json.loads(self.rfile.read(length).decode("utf-8"))
                validate_ballot(data)
            except ValueError as exc:
                self.reply_json(400, {"error": str(exc)})
                return
            if data["packet_id"] != packet_id:
                self.reply_json(409, {"error": "答卷批次已更新，请刷新评分页"})
                return
            status = save_ballot(db, data["ballot_id"], data["scores"])
            if status == 409:
                self.reply_json(409, {"error": "这份评分已提交，分数无法变更"})
            else:
                self.reply_json(status, {"ballot_id": data["ballot_id"]})

        def log_message(self, fmt, *args):
            # 公开评审不需要保留访问者信息或请求内容。
            pass

    with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
        print(f"评分页就绪 http://127.0.0.1:{server.server_port}/", flush=True)
        server.serve_forever()


def verbatim(text):
    """以长度超过原文反引号的代码围栏保留换行和字面标记。"""
    ticks = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, ticks + 1)
    return f"{fence}\n{text}\n{fence}"


def report(answers, packet_id, db, out):
    """以已提交票为准，每份答卷单独统计三个分项及十分制总分。"""
    with closing(sqlite3.connect(db)) as connection:
        ballots = [json.loads(row[0]) for row in connection.execute("SELECT scores FROM ballots")]
    count = len(ballots)
    lines = ["# 三模型中文质感盲测", "", f"答卷批次 `{packet_id}`。已提交人工评分 {count} 份。", ""]
    for question, spec in QUESTIONS.items():
        lines.extend([f"## {spec['title']}", "", "### 原题", "", verbatim(spec["prompt"]), ""])
        for model in MODELS:
            lines.extend([f"### Model {model}", "", verbatim(answers[question][model]), ""])
        rubric = " | ".join(f"{label}（{maximum}）" for label, maximum, _ in spec["rubric"])
        lines.extend(["### 人工评分逐项对比", "", f"| 模型编号 | 票数 | {rubric} | 总分（10） |",
                      "| --- | ---: | ---: | ---: | ---: | ---: |"])
        for model in MODELS:
            rows = [ballot[question][model] for ballot in ballots]
            means = [f"{sum(column) / count:.2f}" for column in zip(*rows)] if count else ["—"] * 3
            total = f"{sum(map(sum, rows)) / count:.2f}" if count else "—"
            lines.append(f"| Model {model} | {count} | {' | '.join(means)} | {total} |")
        lines.append("")
    with out.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write("\n".join(lines))


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest="command", required=True)
    start = commands.add_parser("serve", help="提供匿名评分页")
    export = commands.add_parser("report", help="导出匿名原文与评分汇总")
    for command in (start, export):
        command.add_argument("--packet", type=Path, required=True)
        command.add_argument("--db", type=Path, required=True)
    start.add_argument("--port", type=int, required=True)
    export.add_argument("--out", type=Path, required=True)
    args = cli.parse_args()
    if args.command == "report" and args.out.resolve() in (args.packet.resolve(), args.db.resolve()):
        cli.error("--out 需使用独立的 Markdown 路径")
    # 先核对本次输入与持久库，再开始接收评分或写出报告。
    answers, packet_id = read_packet(args.packet)
    prepare_db(args.db, packet_id)
    if args.command == "serve":
        serve(answers, packet_id, args.db, args.port)
    else:
        report(answers, packet_id, args.db, args.out)


if __name__ == "__main__":
    main()
