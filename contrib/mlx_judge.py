#!/usr/bin/env python3
"""Local yes/no judge for fuzzy probes (MLX, Apple silicon). Never calls a hosted model.

stdin:  {"question": "...", "text": "..."}
stdout: {"ok": true|false, "why": "p_yes=0.91", "p_yes": 0.91}

Settings: "fuzzy_command": ["<venv>/bin/python", "<repo>/contrib/mlx_judge.py", "--model", "<mlx model dir>"]
The model answers the question about the text with Yes or No; ok = P(Yes) >= --threshold.
"""
import argparse
import json
import math
import sys


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", required=True)
    ap.add_argument("--threshold", type=float, default=0.5)
    a = ap.parse_args()
    req = json.loads(sys.stdin.read())
    import os
    import subprocess
    others = [p for p in subprocess.run(["pgrep", "-f", "mlx_lm|mlx\\.core"], capture_output=True,
                                        text=True).stdout.split() if p.strip() and int(p) != os.getpid()]
    if others:  # one MLX job at a time on a shared machine: give no verdict (probe stays unchecked)
        print(json.dumps({"why": "another MLX process is running"}))
        return
    from mlx_lm import load
    import mlx.core as mx
    model, tok = load(a.model)
    msgs = [{"role": "system", "content": "Answer with exactly one word: Yes or No."},
            {"role": "user", "content": "%s\n\n---\n%s\n---\nAnswer Yes or No." % (req["question"], req.get("text", "")[:4000])}]
    try:
        prompt = tok.apply_chat_template(msgs, add_generation_prompt=True, tokenize=False, enable_thinking=False)
    except TypeError:
        prompt = tok.apply_chat_template(msgs, add_generation_prompt=True, tokenize=False)
    ids = mx.array([tok.encode(prompt)])
    logits = model(ids)[0, -1]
    yes = [tok.encode(w)[0] for w in ("Yes", " Yes")]
    no = [tok.encode(w)[0] for w in ("No", " No")]
    ly = max(float(logits[i]) for i in yes)
    ln = max(float(logits[i]) for i in no)
    p = 1 / (1 + math.exp(ln - ly))
    print(json.dumps({"ok": p >= a.threshold, "why": "p_yes=%.2f" % p, "p_yes": round(p, 3)}))


if __name__ == "__main__":
    main()
