"""Fill the TODO job resources in configs/scc.yaml from configs/roles.yaml.

Called by scripts/00_setup.sh. Only values that are still the literal TODO are replaced, so
anything you set by hand is kept, and comments in the file are preserved. `project`, `env_dir`
and `hf_home` are never touched: only you know them.

  gpus        largest `gpus` in configs/roles.yaml (models load one at a time per job)
  gpu_memory  largest `gpu_memory_gb` in configs/roles.yaml, e.g. 24G
  gpu_c       8.0 (bfloat16 and FlashAttention; vLLM itself needs 7.0+)
  h_rt        12:00:00 for GPU jobs, 01:00:00 for analysis
  pe_omp      4 for GPU jobs, 2 for analysis

Run `qgpus` on the login node to confirm the account can actually get these.
"""

import re
from pathlib import Path

# Stdlib only: this runs during setup, before the virtualenv (and PyYAML) exist.
CONFIGS_DIR = Path(__file__).resolve().parent.parent / "configs"
SCC_YAML = CONFIGS_DIR / "scc.yaml"
GPU_DEFAULTS = {"h_rt": '"12:00:00"', "pe_omp": "4", "gpu_c": "8.0"}
CPU_DEFAULTS = {"h_rt": '"01:00:00"', "pe_omp": "2"}


def derive(roles_text):
    def biggest(key, default):
        vals = [
            int(v)
            for v in re.findall(rf"(?m)^\s+{key}:\s*(\d+)\s*(?:#.*)?$", roles_text)
        ]
        return max(vals, default=default)

    return biggest("gpus", 1), biggest("gpu_memory_gb", 0)


def autofill(text, gpus, mem_gb):
    """Return (new_text, [keys filled])."""
    # gpus comes after h_rt in each job, so find which jobs want a GPU first.
    gpu_jobs, cur = set(), None
    for ln in text.splitlines():
        m = re.match(r"^  (\w+):\s*$", ln)
        cur = m.group(1) if m else cur
        gm = re.match(r"^    gpus:\s*(\d+)", ln)
        if gm and int(gm.group(1)) > 0:
            gpu_jobs.add(cur)

    out, filled, job = [], [], None
    for ln in text.splitlines(keepends=True):
        m = re.match(r"^  (\w+):\s*$", ln)
        if m:
            job = m.group(1)
        is_gpu = job in gpu_jobs
        km = re.match(r"^    (\w+):\s*(\"?TODO\"?)\s*(#.*)?$", ln)
        if km and job:
            key = km.group(1)
            if key == "gpu_memory" and mem_gb:
                val = f"{mem_gb}G"
            else:
                val = (GPU_DEFAULTS if is_gpu else CPU_DEFAULTS).get(key)
            if val:
                ln = f"    {key}: {val}\n"
                filled.append(f"{job}.{key}")
        out.append(ln)
    return "".join(out), filled


def main():
    text = SCC_YAML.read_text()
    gpus, mem = derive((CONFIGS_DIR / "roles.yaml").read_text())
    # The GPU-count line comes first in each job, but its value must be known before
    # defaults are chosen, so set the per-job gpus from roles first when it is TODO.
    text = re.sub(r"(?m)^(    gpus:)\s*TODO\s*$", rf"\g<1> {gpus}", text)
    new, filled = autofill(text, gpus, mem)
    if new != SCC_YAML.read_text():
        SCC_YAML.write_text(new)
    print(f"filled {len(filled)} value(s): {', '.join(filled) or 'none'}")


if __name__ == "__main__":
    main()
