#!/usr/bin/env python3
"""Check whether an LLM is usable for building Frank!Framework integrations.

Sends a fixed set of integration-building tasks to any OpenAI-compatible
chat endpoint (llama.cpp server, Ollama, LM Studio, OpenRouter, ...),
validates the generated configurations against FrankConfig.xsd and
measures generation speed.

Only the Python standard library is required. With `lxml` installed the
full XSD validation is used; without it only element names are checked.
"""
import argparse
import json
import os
import re
import statistics
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

try:
    from lxml import etree as LET
except ImportError:  # pragma: no cover - depends on the user's machine
    LET = None

HERE = Path(__file__).resolve().parent
DEFAULT_XSD = HERE / "FrankConfig.xsd"  # bundled copy, when distributed as a zip
if not DEFAULT_XSD.is_file():
    DEFAULT_XSD = HERE.parents[1] / "core/src/main/resources/xml/xsd/FrankConfig.xsd"
ROOTS = ("Configuration", "Module", "Adapter")
MAX_ERRORS_FED_BACK = 15

TOOLS = [
    {"type": "function", "function": {
        "name": "read_file",
        "description": "Read a file from the integration project.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "Path relative to the project root"}},
            "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "validate_configuration",
        "description": "Validate a Frank!Framework configuration file against the schema.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "Path relative to the project root"}},
            "required": ["path"]}}},
]


# --------------------------------------------------------------------------
# Model client
# --------------------------------------------------------------------------

def chat(args, messages, tools=None):
    """Streaming chat completion. Returns text, tool calls and timing figures."""
    body = {"model": args.model, "messages": messages, "stream": True,
            "stream_options": {"include_usage": True}, "max_tokens": args.max_tokens}
    if args.temperature is not None:
        body["temperature"] = args.temperature
    if tools:
        body["tools"] = tools
    headers = {"Content-Type": "application/json"}
    key = os.environ.get(args.api_key_env, "") if args.api_key_env else ""
    if key:
        headers["Authorization"] = "Bearer " + key
    req = urllib.request.Request(args.base_url.rstrip("/") + "/chat/completions",
                                 data=json.dumps(body).encode(), headers=headers)
    content, reasoning, calls, usage = [], [], {}, None
    start = time.monotonic()
    first = None
    shown = start
    print("    waiting for the first token (the model may still be loading or reading the prompt) ...",
          end="", flush=True)
    with urllib.request.urlopen(req, timeout=args.timeout) as resp:
        for raw in resp:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                chunk = json.loads(data)
            except ValueError:
                continue
            if chunk.get("error"):
                raise RuntimeError(json.dumps(chunk["error"]))
            usage = chunk.get("usage") or usage
            for choice in chunk.get("choices") or []:
                delta = choice.get("delta") or {}
                piece = delta.get("content")
                think = delta.get("reasoning_content") or delta.get("reasoning")
                if (piece or think or delta.get("tool_calls")) and first is None:
                    first = time.monotonic()
                if piece:
                    content.append(piece)
                if think:
                    reasoning.append(think)
                now = time.monotonic()
                if (piece or think) and now - shown >= 0.5:
                    shown = now
                    chars = sum(map(len, content)) + sum(map(len, reasoning))
                    phase = "answering" if content else "thinking"
                    print(f"\r    {phase}: about {chars // 4} tokens after {now - start:.0f} s   ",
                          end="", flush=True)
                for tc in delta.get("tool_calls") or []:
                    slot = calls.setdefault(tc.get("index", 0), {"name": "", "arguments": ""})
                    fn = tc.get("function") or {}
                    slot["name"] += fn.get("name") or ""
                    slot["arguments"] += fn.get("arguments") or ""
    end = time.monotonic()
    print("\r" + " " * 90 + "\r", end="", flush=True)
    text, thinking = "".join(content), "".join(reasoning)
    tokens = (usage or {}).get("completion_tokens")
    estimated = not tokens
    if estimated:
        tokens = max(1, (len(text) + len(thinking)) // 4)
    gen_time = max(end - (first or start), 1e-6)
    return {"text": text, "reasoning": thinking,
            "tool_calls": [calls[i] for i in sorted(calls)],
            "seconds": end - start,
            "first_token_seconds": (first - start) if first else None,
            "prompt_tokens": (usage or {}).get("prompt_tokens"),
            "completion_tokens": tokens, "tokens_estimated": estimated,
            "tokens_per_second": tokens / gen_time}


# --------------------------------------------------------------------------
# Checking generated configurations
# --------------------------------------------------------------------------

class Validator:
    def __init__(self, xsd_path):
        self.mode = "none"
        self.schema = None
        self.names = set()
        path = Path(xsd_path)
        if not path.is_file():
            print(f"WARNING: schema not found at {path}; schema checks are skipped. Use --xsd.")
            return
        if LET is not None:
            self.schema = LET.XMLSchema(LET.parse(str(path)))
            self.mode = "xsd"
        else:
            self.names = set(re.findall(r'<xs:element[^>]*\bname="(\w+)"', path.read_text("utf-8")))
            self.mode = "element-names"
            print("NOTE: lxml is not installed; only element names are checked against the schema.\n"
                  "      Run `pip install lxml` for full validation (attributes, nesting).")

    def errors(self, xml_text):
        if self.mode == "xsd":
            doc = LET.fromstring(xml_text.encode("utf-8"))
            if self.schema.validate(doc):
                return []
            return [f"line {e.line}: {e.message}" for e in self.schema.error_log]
        if self.mode == "element-names":
            unknown = sorted({local(e.tag) for e in ET.fromstring(xml_text).iter()} - self.names)
            return [f"Element '{n}' does not exist in Frank!Framework." for n in unknown]
        return []


def local(tag):
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def extract_xml(text):
    """Pull the configuration XML out of a model reply."""
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
    text = re.sub(r"^.*</think>", "", text, flags=re.S)  # unclosed opening tag
    blocks = re.findall(r"```(?:xml)?\s*\n(.*?)```", text, flags=re.S)
    candidates = [b for b in blocks if "<" in b] or [text]
    for cand in reversed(candidates):
        for root in ROOTS:
            start = cand.find("<" + root)
            end = cand.rfind("</" + root + ">")
            if start != -1 and end > start:
                xml = cand[start:end + len(root) + 3]
                if root == "Adapter":
                    xml = "<Configuration>\n" + xml + "\n</Configuration>"
                return xml
    return None


def check_config(task, xml_text, validator):
    """Returns a list of problems; empty means the configuration passed."""
    if xml_text is None:
        return ["No <Configuration> XML document found in the reply."]
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        return [f"The XML is not well-formed: {exc}"]
    problems = list(validator.errors(xml_text))
    elements = [local(e.tag) for e in root.iter()]
    for name in task.get("require", []):
        if name not in elements:
            problems.append(f"Expected a <{name}> element, but there is none.")
    for name in task.get("forbid", []):
        if name in elements:
            problems.append(f"<{name}> does not exist in Frank!Framework and must not be used.")
    for name, count in task.get("min_count", {}).items():
        if elements.count(name) < count:
            problems.append(f"Expected at least {count} <{name}> elements, found {elements.count(name)}.")
    if elements.count("Exit") < task.get("min_exits", 1):
        problems.append(f"Expected at least {task.get('min_exits', 1)} <Exit> elements, "
                        f"found {elements.count('Exit')}.")
    for pipeline in (e for e in root.iter() if local(e.tag) == "Pipeline"):
        targets = {c.get("name") for c in pipeline if c.get("name")}
        targets |= {e.get("name") for e in pipeline.iter() if local(e.tag) == "Exit"}
        for fwd in (e for e in pipeline.iter() if local(e.tag) == "Forward"):
            if fwd.get("path") not in targets:
                problems.append(f"Forward '{fwd.get('name')}' points to '{fwd.get('path')}', "
                                "which is not the name of a pipe or exit in this pipeline.")
    return problems


def check_tool_call(task, reply):
    calls = reply["tool_calls"]
    if not calls:
        return ["The model answered in text instead of calling a tool."]
    call = calls[0]
    if call["name"] not in task["expect_tools"]:
        return [f"Called unknown tool '{call['name']}'."]
    try:
        arguments = json.loads(call["arguments"] or "{}")
    except ValueError:
        return [f"Tool arguments are not valid JSON: {call['arguments'][:200]}"]
    if task["expect_arg_contains"] not in json.dumps(arguments):
        return [f"Tool arguments do not contain '{task['expect_arg_contains']}': {arguments}"]
    return []


# --------------------------------------------------------------------------
# Running
# --------------------------------------------------------------------------

def run_task(args, task, system_prompt, validator, out_dir):
    messages = [{"role": "system", "content": system_prompt},
                {"role": "user", "content": task["prompt"]}]
    is_tool = task.get("type") == "tool"
    result = {"id": task["id"], "attempts": [], "passed_first_try": False, "passed": False}
    for attempt in range(1 if is_tool else args.repair_rounds + 1):
        try:
            reply = chat(args, messages, TOOLS if is_tool else None)
        except (urllib.error.URLError, OSError, RuntimeError) as exc:
            detail = exc.read().decode("utf-8", "replace")[:500] if hasattr(exc, "read") else ""
            result["error"] = f"{exc} {detail}".strip()
            break
        (out_dir / f"{task['id']}.attempt{attempt + 1}.txt").write_text(
            (f"<reasoning>\n{reply['reasoning']}\n</reasoning>\n" if reply["reasoning"] else "")
            + reply["text"] + ("\n" + json.dumps(reply["tool_calls"], indent=2) if reply["tool_calls"] else ""),
            encoding="utf-8")
        if is_tool:
            problems = check_tool_call(task, reply)
        else:
            xml_text = extract_xml(reply["text"])
            problems = check_config(task, xml_text, validator)
            if xml_text:
                (out_dir / f"{task['id']}.xml").write_text(xml_text, encoding="utf-8")
        result["attempts"].append({k: reply[k] for k in (
            "seconds", "first_token_seconds", "prompt_tokens", "completion_tokens",
            "tokens_estimated", "tokens_per_second")} | {"problems": problems})
        if not problems:
            result["passed"] = True
            result["passed_first_try"] = attempt == 0
            break
        messages.append({"role": "assistant", "content": reply["text"]})
        messages.append({"role": "user", "content":
                         "The configuration was rejected with these errors. Return the complete corrected "
                         "configuration.\n- " + "\n- ".join(problems[:MAX_ERRORS_FED_BACK])})
    return result


def fmt(value, pattern="{:.1f}"):
    return pattern.format(value) if isinstance(value, (int, float)) else "-"


def summarise(label, model, results):
    attempts = [a for r in results for a in r["attempts"]]
    speeds = [a["tokens_per_second"] for a in attempts]
    firsts = [a["first_token_seconds"] for a in attempts if a["first_token_seconds"] is not None]
    return {"label": label, "model": model, "tasks": len(results),
            "passed_first_try": sum(r["passed_first_try"] for r in results),
            "passed": sum(r["passed"] for r in results),
            "median_tokens_per_second": statistics.median(speeds) if speeds else None,
            "median_first_token_seconds": statistics.median(firsts) if firsts else None,
            "total_seconds": sum(a["seconds"] for a in attempts),
            "tokens_estimated": any(a["tokens_estimated"] for a in attempts),
            "results": results}


def print_summary(summary):
    print(f"\n{'task':<16}{'result':<22}{'attempts':>9}{'seconds':>9}{'tok/s':>8}")
    for r in summary["results"]:
        if r.get("error"):
            status = "ERROR"
        elif r["passed_first_try"]:
            status = "pass"
        elif r["passed"]:
            status = "pass after repair"
        else:
            status = "FAIL"
        secs = sum(a["seconds"] for a in r["attempts"])
        speed = statistics.mean(a["tokens_per_second"] for a in r["attempts"]) if r["attempts"] else None
        print(f"{r['id']:<16}{status:<22}{len(r['attempts']):>9}{fmt(secs):>9}{fmt(speed):>8}")
        if r.get("error"):
            print(f"    {r['error']}")
        elif not r["passed"]:
            for problem in r["attempts"][-1]["problems"][:4]:
                print(f"    - {problem}")
    n = summary["tasks"]
    approx = " (estimated, the server reported no token counts)" if summary["tokens_estimated"] else ""
    print(f"\nCorrect on first try : {summary['passed_first_try']}/{n}")
    print(f"Correct after repair : {summary['passed']}/{n}")
    print(f"Median speed         : {fmt(summary['median_tokens_per_second'])} tokens/s{approx}")
    print(f"Median time to first token: {fmt(summary['median_first_token_seconds'])} s")
    print(f"Total time           : {fmt(summary['total_seconds'])} s")


def compare(dirs):
    rows = [json.loads((Path(d) / "summary.json").read_text("utf-8")) for d in dirs]
    width = max(18, *(len(r["label"]) + 2 for r in rows))
    print(f"{'':<28}" + "".join(f"{r['label']:>{width}}" for r in rows))
    lines = [("model", lambda r: str(r["model"])[-width + 2:]),
             ("correct on first try", lambda r: f"{r['passed_first_try']}/{r['tasks']}"),
             ("correct after repair", lambda r: f"{r['passed']}/{r['tasks']}"),
             ("median tokens/s", lambda r: fmt(r["median_tokens_per_second"])),
             ("median first token (s)", lambda r: fmt(r["median_first_token_seconds"])),
             ("total time (s)", lambda r: fmt(r["total_seconds"]))]
    for title, get in lines:
        print(f"{title:<28}" + "".join(f"{get(r):>{width}}" for r in rows))
    print()
    ids = [t["id"] for t in rows[0]["results"]]
    for task_id in ids:
        cells = []
        for r in rows:
            hit = next((t for t in r["results"] if t["id"] == task_id), None)
            cells.append("-" if hit is None else "pass" if hit["passed_first_try"]
                         else "repaired" if hit["passed"] else "FAIL")
        print(f"{task_id:<28}" + "".join(f"{c:>{width}}" for c in cells))


def self_test(tasks, validator):
    """Checks the checker: reference solutions must pass, the broken sample must fail."""
    ok = True
    for task in tasks:
        ref = HERE / "reference" / f"{task['id']}.xml"
        if not ref.is_file():
            continue
        problems = check_config(task, extract_xml("```xml\n" + ref.read_text("utf-8") + "```"), validator)
        print(f"{task['id']:<16}{'ok' if not problems else 'UNEXPECTED: ' + '; '.join(problems)}")
        ok &= not problems
    broken = next(t for t in tasks if t["id"] == "fix-broken")
    problems = check_config(broken, extract_xml(broken["prompt"]), validator)
    print(f"{'broken sample':<16}{'ok, rejected with ' + str(len(problems)) + ' problems' if problems else 'UNEXPECTED: accepted'}")
    return ok and bool(problems)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--base-url", default="http://localhost:8080/v1",
                   help="OpenAI-compatible endpoint (default: llama.cpp server on port 8080)")
    p.add_argument("--model", default="local", help="model name sent to the endpoint")
    p.add_argument("--api-key-env", default="", help="name of the environment variable holding the API key")
    p.add_argument("--label", default="", help="name for this run; results go to results/<label>")
    p.add_argument("--xsd", default=str(DEFAULT_XSD), help="path to FrankConfig.xsd")
    p.add_argument("--tasks", default=str(HERE / "tasks.json"))
    p.add_argument("--system-prompt", default=str(HERE / "system-prompt.md"),
                   help="file with the system prompt; point this at the real ViscoFoundry prompt if you have it")
    p.add_argument("--only", default="", help="comma-separated task ids to run")
    p.add_argument("--repair-rounds", type=int, default=2,
                   help="how often validation errors are fed back to the model (default 2)")
    p.add_argument("--max-tokens", type=int, default=8192)
    p.add_argument("--temperature", type=float, default=None, help="default: leave it to the server")
    p.add_argument("--timeout", type=int, default=900, help="seconds per request")
    p.add_argument("--self-test", action="store_true", help="verify the checks without calling a model")
    p.add_argument("--compare", nargs="+", metavar="DIR", help="compare earlier result directories")
    args = p.parse_args()

    if args.compare:
        compare(args.compare)
        return 0
    tasks = json.loads(Path(args.tasks).read_text("utf-8"))
    validator = Validator(args.xsd)
    if args.self_test:
        return 0 if self_test(tasks, validator) else 1
    if args.only:
        tasks = [t for t in tasks if t["id"] in args.only.split(",")]
    system_prompt = Path(args.system_prompt).read_text("utf-8")
    label = args.label or re.sub(r"[^\w.-]+", "_", args.model)
    out_dir = HERE / "results" / label
    out_dir.mkdir(parents=True, exist_ok=True)
    print(f"Endpoint {args.base_url}, model {args.model}, schema check: {validator.mode}")
    results = []
    for task in tasks:
        print(f"  running {task['id']} ...", flush=True)
        results.append(run_task(args, task, system_prompt, validator, out_dir))
    summary = summarise(label, args.model, results)
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print_summary(summary)
    print(f"\nReplies and generated configurations are in {out_dir}")
    return 0 if summary["passed"] == summary["tasks"] else 2


if __name__ == "__main__":
    sys.exit(main())
