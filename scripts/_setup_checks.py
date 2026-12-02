"""Checks that scripts/00_setup.sh runs but that need Python (and huggingface_hub).

Each check prints `PASS|FAIL|WARN  <step>  <message>` lines; 00_setup.sh folds them into its
PASS/FAIL table and its exit code. Nothing here prints a token value.

  python scripts/_setup_checks.py token
  python scripts/_setup_checks.py repos <0|1 allow_todo>
"""

import argparse
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import model_clients  # noqa: E402
from repo_utils import load_yaml  # noqa: E402


def line(status, step, message):
    print(f"{status:<5} {step:<34} {message}")


def check_token():
    if model_clients.hf_token():
        line("PASS", "hf token", "found in the environment (the value is never printed or saved)")
        return
    for path in (pathlib.Path.home() / ".cache/huggingface/token",
                 pathlib.Path.home() / ".huggingface/token"):
        if path.exists():
            line("PASS", "hf token", f"existing huggingface-cli login at {path}")
            return
    line("WARN", "hf token", "none found. Only gated repositories need one:")
    line("WARN", "  fix", "export HF_TOKEN=...   (never write it to a file; this repo is public)")


def check_repos(allow_todo):
    try:
        import huggingface_hub as hub
    except ImportError:
        line("WARN", "gated repo access", "huggingface_hub is not installed yet; cannot check access")
        return
    token = model_clients.hf_token()
    for m in load_yaml("configs/roles.yaml").get("models") or []:
        hf_id = str(m.get("hf_id"))
        alias = m.get("alias")
        if "TODO" in hf_id:
            line("WARN" if allow_todo else "FAIL", f"{alias} hf_id",
                 "still TODO in configs/roles.yaml")
            continue
        try:
            info = hub.model_info(hf_id, token=token)
            gated = getattr(info, "gated", None)
            line("PASS", f"{alias} access",
                 f"{hf_id} @ {str(info.sha)[:12]}" + (f" (gated: {gated})" if gated else ""))
        except Exception as e:
            name, text = type(e).__name__, str(e)
            # Hugging Face answers 401 for a repository that does not exist AND for one you
            # cannot see, so these two cases are indistinguishable from here; say both.
            if "RepositoryNotFound" in name or "404" in text:
                fix = (f"check the id `{hf_id}` in configs/roles.yaml. If it is correct, the repo "
                       f"is gated or private: open https://huggingface.co/{hf_id} , accept the "
                       f"licence with the same account, then export HF_TOKEN=...")
            elif "Gated" in name or "401" in text or "403" in text:
                fix = (f"open https://huggingface.co/{hf_id} , accept the licence with the same "
                       f"account, then export HF_TOKEN=...")
            else:
                fix = "check your network; downloads only work on a login node"
            line("FAIL", f"{alias} access", f"{hf_id}: {name}")
            line("FAIL", "  fix", fix)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("check", choices=["token", "repos"])
    ap.add_argument("allow_todo", nargs="?", default="0",
                    help="1 to report a model whose hf_id is still TODO as a warning")
    args = ap.parse_args()
    if args.check == "token":
        check_token()
    else:
        check_repos(args.allow_todo == "1")
