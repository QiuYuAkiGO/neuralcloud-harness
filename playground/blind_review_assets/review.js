const form = document.querySelector("#ballot");
const tabs = Array.from(form.querySelectorAll('[role="tab"]'));
const answers = Array.from(form.querySelectorAll(".answer"));
const fields = Array.from(form.querySelectorAll("[data-point]"));
const progress = document.querySelector("#progress");
const submit = document.querySelector("#submit");
const status = document.querySelector("#status");
let pending;

// 切题只改变可见题面，两题已填写的评分继续保存在各自的表单控件里。
function showQuestion(selected) {
  for (const tab of tabs) {
    const active = tab === selected;
    tab.setAttribute("aria-selected", String(active));
    tab.tabIndex = active ? 0 : -1;
    document.getElementById(tab.getAttribute("aria-controls")).hidden = !active;
  }
}

function showStatus(message, state = "") {
  status.textContent = message;
  status.className = state;
}

function updateProgress() {
  let complete = 0;
  for (const answer of answers) {
    const points = Array.from(answer.querySelectorAll("[data-point]"), field => field.value);
    const filled = points.every(value => value !== "");
    const total = filled ? points.reduce((sum, value) => sum + Number(value), 0) : "—";
    answer.querySelector("output").textContent = `${total} / 10`;
    complete += Number(filled);
  }
  progress.textContent = `${complete} / ${answers.length} 份已评分`;
}

tabs.forEach((tab, index) => {
  tab.addEventListener("click", () => showQuestion(tab));
  tab.addEventListener("keydown", event => {
    const destinations = {
      ArrowLeft: (index + tabs.length - 1) % tabs.length,
      ArrowRight: (index + 1) % tabs.length,
      Home: 0,
      End: tabs.length - 1,
    };
    if (!Object.hasOwn(destinations, event.key)) return;
    event.preventDefault();
    const selected = tabs[destinations[event.key]];
    showQuestion(selected);
    selected.focus();
  });
});
form.addEventListener("change", updateProgress);
updateProgress();

form.addEventListener("submit", async event => {
  event.preventDefault();
  if (submit.disabled) return;
  if (!pending) {
    const missing = fields.find(field => field.value === "");
    if (missing) {
      const question = missing.closest(".answer").dataset.question;
      showQuestion(tabs.find(tab => tab.getAttribute("aria-controls") === question));
      showStatus("请为每份答卷填完三个分项。", "error");
      missing.focus();
      return;
    }
    const scores = Object.fromEntries(tabs.map(tab => [tab.getAttribute("aria-controls"), {}]));
    for (const answer of answers) {
      scores[answer.dataset.question][answer.dataset.model] = Array.from(
        answer.querySelectorAll("[data-point]"), field => Number(field.value),
      );
    }
    pending = {
      packet_id: form.elements.packet_id.value,
      ballot_id: form.elements.ballot_id.value,
      scores,
    };
    fields.forEach(field => { field.disabled = true; });
  }

  // 若网络丢失回执，沿用原票号和分数重发，避免重复计票。
  submit.disabled = true;
  showStatus("正在保存评分…");
  try {
    const response = await fetch("/api/ratings", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(pending),
      signal: AbortSignal.timeout(15000),
    });
    const receipt = await response.json();
    if (response.ok && receipt.ballot_id === pending.ballot_id) {
      showStatus("评分已保存。谢谢参与。", "saved");
      submit.textContent = "已提交";
    } else if (response.status === 409) {
      showStatus(receipt.error, "error");
    } else if (response.status === 400) {
      pending = undefined;
      fields.forEach(field => { field.disabled = false; });
      submit.disabled = false;
      submit.textContent = "提交评分";
      showStatus(receipt.error, "error");
    } else {
      throw new Error("No durable receipt");
    }
  } catch {
    submit.disabled = false;
    submit.textContent = "重试提交";
    showStatus("暂未收到保存回执，可重试提交这份评分。", "error");
  }
});
