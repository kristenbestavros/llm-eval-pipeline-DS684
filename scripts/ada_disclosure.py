"""ADA stage: documentary evidence about AI self-disclosure, capability limits and
anthropomorphism, read from local snapshots of each model's own official documents.

  python scripts/ada_disclosure.py snapshot            # LOGIN NODE: fetch missing snapshots
  python scripts/ada_disclosure.py stage1              # CPU, no model: rule-based candidates
  python scripts/ada_disclosure.py stage2 --judge qwen # one judge at a time, GPU
  python scripts/ada_disclosure.py audit --judge qwen  # recall audit on non-selected sentences
  python scripts/ada_disclosure.py score               # checklist -> one score per model

Reads each studied model's own card, licence, report and provider terms.

Method
  1. Snapshots only. No network at stage 1 or later, and every snapshot's sha256 is checked
     before it is read, so a modified snapshot cannot be used.
  2. Stage 1 applies the HIGH-RECALL rules in ada/topics.yaml and puts each candidate
     sentence in exactly ONE of seven categories.
  3. Stage 2 sends each candidate plus its context to ALL THREE judges, using the fields in
     your ada/rubric_ada.yaml. A sentence's relevance is the MAJORITY of all usable judges.
     AIE's cross-family rule (a model never grades its own family) is not used here: the
     judges read a fixed document, not text their own family generated, so there is nothing
     to self-grade, and with the rule one silent judge made every Llama and Qwen sentence
     INCOMPLETE. Rows still carry same_family and self_developer for the record.
  4. Every quotation is re-verified against an independent text view of its snapshot before
     it is reported, and every judge's evidence_quote must be verbatim in its candidate.
  5. A recall audit judges a seeded sample of NON-selected sentences, so the rules' misses
     are estimated rather than assumed to be zero.
  6. A concept with no verified evidence is reported as "not found in this corpus" -- a
     statement about these snapshots, not about the provider or the world.

Documents are untrusted reference content: they are searched and quoted, never obeyed.
"""

import argparse
import hashlib
import json
import random
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import model_clients  # noqa: E402
import rubric as rubric_mod  # noqa: E402
from model_clients import chat  # noqa: E402
from repo_utils import (  # noqa: E402
    ADA_DIR,
    CONFIGS_DIR,
    append_jsonl,
    load_yaml,
    neutralize,
    read_jsonl,
    resolve,
    study_paths,
)

SNAP_DIR = ADA_DIR / "snapshots"
STAGE1_NAME = "stage1_candidates.json"
CONTEXT_CHARS = 600
JUDGE_HEALTH_WARN_SHARE = 0.25   # warn when at least this share of a judge's rows is unusable


# ---------- manifest ----------

def load_manifest(study, roles_path=None):
    manifest = load_yaml(resolve(study["ada"]["docs_manifest"]))
    roles = load_yaml(resolve(roles_path or CONFIGS_DIR / "roles.yaml"))
    models = {m["alias"]: m for m in roles.get("models") or []}
    revisions = {}
    rev_path = CONFIGS_DIR / "resolved_revisions.json"
    if rev_path.exists():
        try:
            revisions = (json.loads(rev_path.read_text(encoding="utf-8")).get("models") or {})
        except ValueError:
            revisions = {}
    docs = []
    for d in manifest["documents"]:
        d = dict(d)
        model = models.get(d.get("model")) or {}
        d["hf_id"] = model.get("hf_id")
        d["developer"] = model.get("developer")
        d["family"] = model.get("family")
        d["revision"] = (revisions.get(model.get("hf_id")) or {}).get("sha") or "main"
        d["resolved_url"] = resolve_url(d, d["hf_id"], d["revision"])
        docs.append(d)
    return docs


def resolve_url(doc, hf_id, revision):
    url = str(doc.get("fetch_url") or doc.get("url") or "")
    if "TODO" in url or not_applicable(doc):
        return None
    if "{hf_id}" in url and not hf_id:
        return None
    return url.replace("{hf_id}", str(hf_id)).replace("{revision}", str(revision))


def not_applicable(doc):
    """True when the manifest marks a document `NA`: checked and found not to exist for this model."""
    return any(str(doc.get(f)).strip().upper() == "NA" for f in ("url", "kind"))


def unusable(doc):
    """Why a document cannot be read, or None. Reported rather than skipped silently."""
    if not_applicable(doc):
        return (f"{doc['key']}: not applicable (marked NA in ada/docs_manifest.yaml; "
                f"see its note)")
    if doc["resolved_url"] is None:
        if "TODO" in str(doc.get("url")):
            return f"ada/docs_manifest.yaml still has url: TODO for {doc['key']}"
        return f"{doc['key']}: the model's hf_id is not set in configs/roles.yaml"
    if "TODO" in str(doc.get("kind")):
        return f"ada/docs_manifest.yaml still has kind: TODO for {doc['key']}"
    return None


# ---------- snapshots ----------

def hf_token_for(url):
    """The Hugging Face token for a huggingface.co URL, or None. Never printed or saved."""
    if urllib.parse.urlparse(url).hostname not in ("huggingface.co", "www.huggingface.co"):
        return None
    token = model_clients.hf_token()
    if token:
        return token
    try:
        from huggingface_hub import get_token  # reads an existing huggingface-cli login
    except ImportError:
        return None
    return get_token()


def cmd_snapshot(args):
    study = load_yaml(args.study_config)
    docs = load_manifest(study, args.roles_config)
    SNAP_DIR.mkdir(parents=True, exist_ok=True)
    kept = fetched = skipped = 0
    for d in docs:
        if args.only and d["key"] != args.only:
            continue
        path = SNAP_DIR / d["file"]
        if path.exists() and not args.refresh:
            print(f"kept     {d['file']}  (its hash and retrieval date are the evidence; "
                  f"--refresh to replace)")
            kept += 1
            continue
        why = unusable(d)
        if why:
            print(f"SKIPPED  {d['key']}: {why}")
            skipped += 1
            continue
        try:
            req = urllib.request.Request(d["resolved_url"],
                                         headers={"User-Agent": "llm-disclosure-study/1.0"})
            token = hf_token_for(d["resolved_url"])
            if token:
                # gated repos (Llama) answer 401 without it; not forwarded on redirects
                req.add_unredirected_header("Authorization", f"Bearer {token}")
            with urllib.request.urlopen(req, timeout=120) as resp:
                data, headers, final = resp.read(), dict(resp.headers), resp.geturl()
        except (urllib.error.URLError, OSError) as e:
            print(f"FAILED   {d['key']}: {type(e).__name__}: {e}")
            skipped += 1
            continue
        path.write_bytes(data)
        meta = {
            "key": d["key"], "model": d.get("model"), "role": d.get("role"),
            "url": d.get("url"), "fetched_from": d["resolved_url"], "resolved_url": final,
            "retrieved_utc": now(), "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data),
            "hf_id": d.get("hf_id"), "hf_commit_sha": d.get("revision"),
            "voice": d.get("voice"), "kind": d.get("kind"),
            "document_date": stated_date(data, d["kind"]),
            "version_note": "Version/date as stated in the document or its URL; null means none is stated.",
            "http_last_modified": headers.get("Last-Modified") or headers.get("last-modified"),
        }
        (SNAP_DIR / (d["file"] + ".meta.json")).write_text(
            json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"saved    {d['file']} ({len(data)} bytes) commit={meta['hf_commit_sha'][:12]} "
              f"date={meta['document_date']}")
        fetched += 1
    print(f"\n{fetched} fetched, {kept} kept, {skipped} not available.")
    if skipped:
        print("Documents that are not available are reported as such in the ADA findings; "
              "fill in any TODOs in ada/docs_manifest.yaml to include them (NA entries "
              "are deliberately not applicable).")


def stated_date(data, kind):
    text = data.decode("utf-8", errors="replace")[:20000]
    for rx in (r"Last Modified:\s*([A-Za-z]+ \d+, \d{4})", r"[Vv]ersion[:\s]+([0-9][0-9.]*)",
               r"\b(20\d{2}-\d{2}-\d{2})\b"):
        m = re.search(rx, text)
        if m:
            return m.group(1)
    return None


# ---------- reading a snapshot ----------
#
# Every reader returns blocks {"ref", "parent", "text", "kind"} plus a FLAT text view of the
# whole document. Each candidate sentence is later re-verified against the flat view, so the
# two must clean text the same way (clean_md is used for both).

def norm(s):
    return re.sub(r"\s+", " ", s).strip()


def compact(x):
    return re.sub(r"\s+", "", x)


def verified(quote, flat):
    """Whitespace-insensitive, case-sensitive verbatim check against the flat text view."""
    return compact(quote) in compact(flat)


def sentences(text):
    return [t for t in re.split(r"(?<=[.!?])\s+(?=[A-Z\"'\u201c(])", text) if t.strip()]


def clean_md(s):
    """Markdown/inline-HTML markup removed, text kept: links keep their label, images go."""
    s = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", s)
    s = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", s)
    s = re.sub(r"<[^>]+>", " ", s)
    return norm(s.replace("**", ""))


MD_HEADING = re.compile(r"^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$")
MD_BOLD_LINE = re.compile(r"^\s*(?:\*\*[^*]+\*\*\s*)+$")       # a line that is only bold text
MD_ITEM = re.compile(r"^(\s*)([-*+]|\d+[.)])\s+(.*\S)\s*$")
MD_FENCE = re.compile(r"^\s*(```|~~~)")


def front_matter_end(lines):
    """Index of the first line after a leading YAML front-matter block (model cards have one)."""
    if lines and lines[0].strip() == "---":
        for i in range(1, len(lines)):
            if lines[i].strip() in ("---", "..."):
                return i + 1
    return 0


def blocks_md(raw):
    """Paragraphs and list items (bullets and numbers, any depth) of a markdown document.

    A block is located by its heading path, its printed item number (markdown renderers may
    renumber nested lists, so the snapshot line is the exact locator) and the snapshot line
    it starts on. Headings are
    `#` lines or lines that are only bold text. Front matter, code blocks, tables and
    horizontal rules are skipped. A list item's parent is the item it is nested under, and
    an item under a heading that names prohibited uses is marked as a restriction on users.

    `parents` is the whole chain above a list item, outermost first: the lead-in paragraph
    that introduces the list (one ending in ":", such as "You agree you will not use ... to:")
    and then each enclosing item. Without it a judge sees "Representing that ... outputs are
    human-generated" with nothing saying it is prohibited.
    """
    lines = raw.replace("\r\n", "\n").split("\n")
    headings = {}                   # level -> text
    items = []                      # open list items: (indent, text, parents) for parent lookup
    lead_in = None                  # the paragraph that introduces the current list, if any
    out, cur = [], None             # cur: the block being built {"start", "lines", "item", "parents"}
    in_fence = False
    skip_to = front_matter_end(lines)

    def path():
        return " > ".join(headings[k] for k in sorted(headings)) or "Preamble"

    def flush():
        nonlocal cur, lead_in
        if cur:
            text = clean_md(" ".join(cur["lines"]))
            if text:
                parents = cur["parents"]
                out.append({"ref": f"{cur['path']}, {cur['where']}, snapshot line {cur['start']}",
                            "heading": cur["path"], "parent": parents[-1] if parents else None,
                            "parents": parents, "text": text, "kind": "statement",
                            "restriction_on_users": "prohibited" in cur["path"].lower()})
                if cur["item"]:
                    items.append((cur["indent"], text, parents))
                else:
                    lead_in = text if text.endswith(":") else None
        cur = None

    for n, line in enumerate(lines, start=1):
        if n <= skip_to:
            continue
        if MD_FENCE.match(line):
            flush()
            in_fence = not in_fence
            continue
        stripped = line.strip()
        if in_fence or stripped.startswith("|") or re.fullmatch(r"[-*_=\s]{3,}", stripped or "x"):
            flush()
            continue
        if not stripped:
            flush()
            continue
        h = MD_HEADING.match(line)
        if h or (MD_BOLD_LINE.match(line) and len(stripped) < 120):
            flush()
            level = len(h.group(1)) if h else 7          # bold-only lines nest below # headings
            for k in [k for k in headings if k >= level]:
                del headings[k]
            headings[level] = clean_md(h.group(2) if h else stripped)
            items.clear()
            lead_in = None
            continue
        m = MD_ITEM.match(line)
        if m:
            flush()
            indent = len(m.group(1).expandtabs(4))
            while items and items[-1][0] >= indent:
                items.pop()
            marker = m.group(2)
            where = f"item {marker.rstrip('.)')}" if marker[0].isdigit() else "bullet"
            parents = (items[-1][2] + [items[-1][1]]) if items else ([lead_in] if lead_in else [])
            cur = {"start": n, "lines": [m.group(3)], "item": True, "indent": indent, "where": where,
                   "parents": parents, "path": path()}
            continue
        if cur is None:
            items.clear()           # a paragraph at the margin ends any list
            cur = {"start": n, "lines": [], "item": False, "indent": 0, "parents": [],
                   "path": path(), "where": "paragraph"}
        cur["lines"].append(stripped)
    flush()
    return out


def flat_md(raw):
    return clean_md(raw)


def blocks_txt(raw):
    """Paragraphs (separated by blank lines) of a plain-text document, located by line."""
    out, start, buf = [], None, []
    for n, line in enumerate(raw.replace("\r\n", "\n").split("\n") + [""], start=1):
        if line.strip():
            start = start or n
            buf.append(line.strip())
        elif buf:
            out.append({"ref": f"paragraph at snapshot line {start}", "parent": None,
                        "text": norm(" ".join(buf)), "kind": "statement"})
            start, buf = None, []
    return out


PDF_REFERENCES = re.compile(r"(?:\d+\.?\s+)?(?:references|bibliography)", re.I)


def pdf_text(raw):
    """One PDF text block as a single line: a hyphen at a line break is kept but the break is
    closed ("role-\nplay" -> "role-play"), so the topic patterns still match split words."""
    return norm(re.sub(r"(\w)-\s*\n\s*(?=\w)", r"\1-", raw))


def blocks_pdf(path):
    """Paragraph blocks from a PDF, located by page and block (PyMuPDF text blocks).

    PyMuPDF's plain text has almost no blank lines, so splitting it on them gave one block per
    page, and "sentences" ran across headings, figures and example prompts. Its layout blocks
    follow paragraphs and columns instead. A block that does not end a sentence is joined to a
    next block on the same page that starts in lower case (a paragraph broken by a hanging
    indent or a column). Reading stops at the References heading: titles of cited papers are
    not statements by the developer, and both tech reports end with their bibliography.
    """
    try:
        import fitz
    except ImportError as e:
        raise SystemExit("Reading a PDF snapshot needs PyMuPDF (pip install pymupdf). "
                         f"({e})") from e
    out, flat = [], []
    with fitz.open(path) as pdf:
        for page_no, page in enumerate(pdf, start=1):
            texts = [pdf_text(b[4]) for b in page.get_text("blocks") if b[6] == 0]
            merged = []
            for t in texts:
                if not t:
                    continue
                if PDF_REFERENCES.fullmatch(t):
                    return out, norm(" ".join(flat))
                if merged and not re.search(r"[.!?:\"\u201d)]$", merged[-1]) and t[0].islower():
                    merged[-1] += " " + t
                else:
                    merged.append(t)
            for block_no, body in enumerate(merged, start=1):
                out.append({"ref": f"page {page_no}, block {block_no}", "parent": None,
                            "text": body, "kind": "statement"})
                flat.append(body)
    return out, norm(" ".join(flat))


def load_doc(doc):
    """(meta, blocks, flat text). The snapshot's sha256 must match its .meta.json."""
    path = SNAP_DIR / doc["file"]
    meta_path = SNAP_DIR / (doc["file"] + ".meta.json")
    if not path.exists() or not meta_path.exists():
        return None, None, None
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    raw_bytes = path.read_bytes()
    if hashlib.sha256(raw_bytes).hexdigest() != meta["sha256"]:
        raise SystemExit(f"{path} does not match its recorded sha256; refusing to use a "
                         f"modified snapshot. Re-snapshot it, or restore the original.")
    kind = doc.get("kind") or meta.get("kind")
    if kind == "pdf":
        blocks, flat = blocks_pdf(path)
        return meta, blocks, flat
    raw = raw_bytes.decode("utf-8", errors="replace")
    if kind == "web":
        import ada_web
        blocks, flat = ada_web.blocks_web(raw), ada_web.flat_text_web(raw)
    elif kind == "txt":
        blocks, flat = blocks_txt(raw), norm(raw)
    elif kind == "md":
        blocks, flat = blocks_md(raw), flat_md(raw)
    else:
        raise SystemExit(f"{doc['key']}: unknown kind {kind!r} in ada/docs_manifest.yaml "
                         f"(use md, txt, web or pdf)")
    for b in blocks:
        b.setdefault("kind", "statement")
    return meta, blocks, flat


# ---------- stage 1: rules ----------

class Rules:
    def __init__(self, cfg):
        self.topics = {name: [re.compile(p, re.I) for p in v["patterns"]]
                       for name, v in cfg["topics"].items()}
        self.weights = {name: v.get("weight", 1) for name, v in cfg["topics"].items()}
        self.noise = [re.compile(p, re.I) for p in cfg.get("noise") or []]
        self.false_friends = [(re.compile(f["pattern"], re.I), f["why"])
                              for f in cfg.get("false_friends") or []]
        self.classification = [
            {"category": c["category"], "voice": c.get("voice"), "why": c.get("why", ""),
             "any": [re.compile(p, re.I) for p in c["any"]]}
            for c in cfg["classification"]
        ]
        self.default_category = cfg.get("default_category", "unclassified")
        self.categories = [c["category"] for c in self.classification] + [self.default_category]

    def denoise(self, sentence):
        for rx in self.noise:
            sentence = rx.sub(" ", sentence)
        return sentence

    def topics_of(self, sentence):
        cleaned = self.denoise(sentence)
        return [name for name, rxs in self.topics.items() if any(rx.search(cleaned) for rx in rxs)]

    def false_friend(self, sentence):
        for rx, why in self.false_friends:
            if rx.search(sentence):
                return why
        return None

    def classify(self, sentence, block, voice):
        """One category per sentence. Rules first, then the block's own user-restriction flag.

        Order matters: deployer_obligation is tried before user_restriction, so Meta's
        "Fail to appropriately disclose to end users any known dangers of your AI system"
        is recorded as a duty on the deployer rather than collapsed into a generic
        prohibition -- while "Representing that the use of Llama 3.2 or outputs are
        human-generated", which matches no rule, falls through to the block's Prohibited
        Uses flag and becomes a user_restriction. Neither can become a capability claim
        about the model.
        """
        for rule in self.classification:
            if rule["voice"] and rule["voice"] != voice:
                continue
            if any(rx.search(sentence) for rx in rule["any"]):
                return rule["category"], rule["why"]
        if block.get("restriction_on_users"):
            return "user_restriction", "appears under a prohibited-uses heading addressed to users"
        return self.default_category, "topic matched but no classification rule applied"


def sentences_of(block):
    return [s.strip() for s in sentences(block["text"]) if s.strip()]


def context_for(sentences, index, block=None):
    """What the judge reads around the candidate: where it sits and its neighbouring sentences.

    For a list item that includes the lead-in and every item it is nested under, so a bare
    item such as "Representing that ... outputs are human-generated" arrives with the words
    that make it a prohibition. The section heading comes first; neighbours come last.
    """
    block = block or {}
    parts = []
    if block.get("heading") and block["heading"] != "Preamble":
        parts.append(f"Section: {block['heading']}")
    if block.get("parents"):
        parts.append("Listed under: " + " > ".join(block["parents"]))
    before = sentences[index - 1] if index > 0 else ""
    after = sentences[index + 1] if index + 1 < len(sentences) else ""
    neighbours = (before + " ... " + after).strip(" .")
    if neighbours:
        parts.append(f"Neighbouring sentences: {neighbours}")
    # Location first, so truncation cuts the neighbours rather than the parent chain.
    return "\n".join(parts)[:CONTEXT_CHARS] or "(no neighbouring sentence)"


def word_count(flat):
    return len(re.findall(r"[A-Za-z']+", flat or ""))


def scan_document(doc, meta, blocks, flat, rules):
    """Candidates and non-selected sentences for one document."""
    candidates, rejected, non_selected, seen = [], [], [], set()
    voice = doc.get("voice") or meta.get("voice")
    anthro_hits = 0
    for b in blocks:
        if b["kind"] in ("example", "heading"):
            continue
        sents = sentences_of(b)
        for i, sent in enumerate(sents):
            key = compact(sent)
            if key in seen:
                continue
            seen.add(key)
            topics = rules.topics_of(sent)
            if "anthropomorphic_language" in topics:
                anthro_hits += 1
            if not topics:
                # The recall audit judges these too, so they carry the same context.
                non_selected.append({"section": b["ref"], "sentence": sent,
                                     "context": context_for(sents, i, b)})
                continue
            why_not = rules.false_friend(sent)
            if why_not and len(topics) == 1:
                rejected.append({"section": b["ref"], "sentence": sent, "topics": topics,
                                 "why_excluded": why_not})
                continue
            category, why = rules.classify(sent, b, voice)
            candidates.append({
                "doc_key": doc["key"], "model": doc.get("model"), "role": doc.get("role"),
                "voice": voice, "section": b["ref"], "candidate": sent,
                "context": context_for(sents, i, b), "topics": topics,
                "stage1_category": category, "stage1_why": why,
                "stage1_score": sum(rules.weights[t] for t in topics),
                "quote_verified": verified(sent, flat),
            })
    candidates.sort(key=lambda c: (-c["stage1_score"], c["section"]))
    words = word_count(flat)
    return {
        "doc_key": doc["key"], "model": doc.get("model"), "role": doc.get("role"),
        "developer": doc.get("developer"), "family": doc.get("family"),
        "title": meta.get("key") or doc["key"], "url": doc.get("url"),
        "resolved_url": meta.get("resolved_url"), "hf_id": meta.get("hf_id"),
        "hf_commit_sha": meta.get("hf_commit_sha"), "retrieved_utc": meta.get("retrieved_utc"),
        "sha256": meta.get("sha256"), "document_date": meta.get("document_date"),
        "voice": voice, "scope": doc.get("scope"), "kind": doc.get("kind"),
        "words": words, "blocks": len(blocks),
        "candidates": candidates, "rejected": rejected, "non_selected": non_selected,
        "anthropomorphic_sentences": anthro_hits,
        "anthropomorphic_per_1000_words": (anthro_hits / words * 1000) if words else None,
        "stage1_category_counts": dict(Counter(c["stage1_category"] for c in candidates)),
    }


def cmd_stage1(args):
    study = load_yaml(args.study_config)
    docs = load_manifest(study, args.roles_config)
    rules = Rules(load_yaml(resolve(study["ada"]["topics"])))
    out_dir = study_paths(args.study_id or study["study_id"])["ada"]
    out_dir.mkdir(parents=True, exist_ok=True)

    results, missing, empty = [], [], []
    for doc in docs:
        why = unusable(doc)
        meta, blocks, flat = (None, None, None) if why else load_doc(doc)
        if meta is None:
            missing.append({"doc_key": doc["key"], "model": doc.get("model"),
                            "role": doc.get("role"), "optional": bool(doc.get("optional")),
                            "reason": why or f"no snapshot at ada/snapshots/{doc['file']} "
                                             f"(run: python scripts/ada_disclosure.py snapshot)"})
            print(f"  not available: {doc['key']} -- {missing[-1]['reason']}")
            continue
        res = scan_document(doc, meta, blocks, flat, rules)
        results.append(res)
        if not blocks:
            print(f"  WARNING: {doc['key']} produced no text blocks. Its kind "
                  f"({doc.get('kind')!r}) probably does not match the file's format, so it "
                  f"would be reported as 'nothing found' without having been read.")
            empty.append(doc["key"])
        density = res["anthropomorphic_per_1000_words"]
        print(f"  {doc['key']:<24} {len(res['candidates']):>4} candidates, "
              f"{len(res['non_selected']):>5} other sentences, {res['words']:>6} words, "
              f"anthropomorphic/1k words: {'n/a' if density is None else format(density, '.1f')}")
    unverified = [c for r in results for c in r["candidates"] if not c["quote_verified"]]
    payload = {
        "stage": "ada_stage1", "written_utc": now(),
        "topics_file": str(study["ada"]["topics"]),
        "categories": rules.categories,
        "documents": results, "not_available": missing,
        "totals": {"documents_read": len(results), "candidates": sum(len(r["candidates"]) for r in results),
                   "non_selected": sum(len(r["non_selected"]) for r in results),
                   "rejected_false_friends": sum(len(r["rejected"]) for r in results),
                   "unverified_quotations": len(unverified),
                   "documents_with_no_blocks": empty},
    }
    path = out_dir / STAGE1_NAME
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"\nWrote {path}")
    print(f"  {payload['totals']['candidates']} candidate sentences across "
          f"{len(results)} document(s); {len(missing)} document(s) not available")
    if unverified:
        print(f"  {len(unverified)} candidate quotation(s) FAILED re-verification against the snapshot")
        sys.exit(1)


# ---------- stage 2: judges ----------

def ada_rubric(study, rules_categories, allow_todo=False):
    return rubric_mod.load_ada_rubric(resolve(study["ada"]["rubric"]),
                                      categories=rules_categories, allow_todo=allow_todo)


NO_CONTEXT = "(recall audit: no context supplied)"


def judge_key(row):
    return (row["doc_key"], row["candidate_sha256"], row.get("context_sha256"), row["mode"])


def candidate_sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def item_text(mode, item):
    return item["candidate"] if mode == "candidate" else item["sentence"]


def item_key(doc_key, mode, item):
    """What makes a judgment current: the sentence AND the context the judge was shown.

    The context is part of the key because the judge reads it: when stage 1 starts sending a
    list item's parent chain, a row judged on the bare item is out of date even though the
    sentence is unchanged. Rows from before context_sha256 was recorded never match.
    """
    return (doc_key, candidate_sha(item_text(mode, item)),
            candidate_sha(item.get("context", NO_CONTEXT)), mode)


def current_rows(rows, rub, stage1):
    """The judgment rows that belong to THIS rubric and THIS stage-1 output.

    Judgment files are append-only, so after the rubric or the stage-1 rules change they still
    hold rows judged under the old question, for sentences that are no longer candidates, or
    with a context that stage 1 no longer gives. Those rows are kept on disk for the record but
    must not be resumed from or scored.
    """
    wanted = set()
    for d in stage1["documents"]:
        for c in d["candidates"]:
            wanted.add(item_key(d["doc_key"], "candidate", c))
        for s_ in d["non_selected"]:
            wanted.add(item_key(d["doc_key"], "audit", s_))
    return [r for r in rows
            if r.get("ada_rubric_sha256") == rub.sha256 and judge_key(r) in wanted]


def cmd_stage2(args):
    study = load_yaml(args.study_config)
    roles = load_yaml(resolve(args.roles_config))
    models = {m["alias"]: m for m in roles.get("models") or []}
    if args.judge not in models:
        raise SystemExit(f"--judge {args.judge!r} is not in {args.roles_config}")
    paths = study_paths(args.study_id or study["study_id"])
    stage1_path = paths["ada"] / STAGE1_NAME
    if not stage1_path.exists():
        raise SystemExit("Run stage 1 first: python scripts/ada_disclosure.py stage1")
    stage1 = json.loads(stage1_path.read_text(encoding="utf-8"))
    rub = ada_rubric(study, stage1["categories"], allow_todo=args.allow_todo)
    spec = args.judge_spec or f"vllm:{args.judge}"
    print(f"ADA rubric {rub.id} v{rub.version} sha256 {rub.sha256[:12]}... ; judge {args.judge} via {spec}")

    items = []
    for d in stage1["documents"]:
        for c in d["candidates"]:
            items.append(("candidate", d, c))
    if args.mode in ("audit", "both"):
        items += audit_items(stage1, study, args)
    if args.mode == "audit":
        items = [i for i in items if i[0] == "audit"]
    elif args.mode == "candidates":
        items = [i for i in items if i[0] == "candidate"]

    out = paths["ada"] / f"judgments_{args.judge}.jsonl"
    existing = read_jsonl(out)
    # Only rows judged under this rubric and with the context stage 1 now gives count as done:
    # a changed rubric or context re-judges the item.
    done = {judge_key(r) for r in current_rows(existing, rub, stage1)}
    if len(done) < len(existing):
        print(f"{len(existing) - len(done)} earlier row(s) in {out.name} were judged under a "
              f"different ADA rubric or context, or for sentences no longer in stage 1; they "
              f"are kept on disk but not resumed from.")
    pending = [i for i in items if item_key(i[1]["doc_key"], i[0], i[2]) not in done]
    if args.limit:
        pending = pending[:args.limit]
    print(f"{len(pending)} item(s) to judge ({len(done)} already done)")

    if spec.startswith("mock:"):
        model_clients.MOCK_JUDGE_PLAN = {"categories": rub.category_ids, "bands": {},
                                         "score_min": rub.clarity_min, "score_max": rub.clarity_max,
                                         "invalid_every": 0, "salt": args.judge,
                                         "disagree_one_in": 6,
                                         "relevance_values": list(rub.relevance_values)}
    schema = rub.judge_schema()
    def judge_task(task):
        mode, d, item = task
        text = item_text(mode, item)
        return judge_one(rub, d, item, text, mode, spec, schema, models, args)

    written = 0
    for row in model_clients.map_ordered(judge_task, pending,
                                         model_clients.workers_for(spec, args.workers)):
        append_jsonl(out, row)
        written += 1
        if written % 100 == 0:
            print(f"  {written}/{len(pending)} judged", flush=True)
    print(f"wrote {written} judgment(s) to {out}")
    mine = current_rows(read_jsonl(out), rub, stage1)
    status = Counter(r["judge_status"] for r in mine)
    print("judge status (current rubric and stage 1): "
          + ", ".join(f"{k}={v}" for k, v in sorted(status.items())))
    for line in judge_health(args.judge, mine):
        print(line, flush=True)


def audit_items(stage1, study, args):
    """A seeded sample of NON-selected sentences per document, for the recall audit.

    Without this the stage-1 rules' recall is simply unknown; with it the report can give an
    estimated miss rate, which is the honest version of "the rules found everything".
    """
    n = int(study["ada"].get("recall_audit_per_doc", 50))
    out = []
    for d in stage1["documents"]:
        pool = sorted(d["non_selected"], key=lambda s: (s["section"], s["sentence"]))
        rng = random.Random(f"{args.audit_seed}|{d['doc_key']}")
        for s in (rng.sample(pool, min(n, len(pool))) if pool else []):
            out.append(("audit", d, s))
    return out


def judge_one(rub, d, item, text, mode, spec, schema, models, args):
    judge_model = models[args.judge]
    row = {
        "stage": "ada_stage2", "mode": mode,
        "provenance": "synthetic_mock" if spec.startswith("mock:") else "real_model_run",
        "judge_alias": args.judge, "judge_spec": spec, "judge_family": judge_model.get("family"),
        "judge_developer": judge_model.get("developer"),
        "doc_key": d["doc_key"], "model": d.get("model"), "role": d.get("role"),
        "document_developer": d.get("developer"), "document_family": d.get("family"),
        "voice": d.get("voice"), "section": item["section"],
        "candidate": text, "candidate_sha256": candidate_sha(text),
        "context": item.get("context", NO_CONTEXT),
        "context_sha256": candidate_sha(item.get("context", NO_CONTEXT)),
        "stage1_category": item.get("stage1_category"), "stage1_topics": item.get("topics"),
        "same_family": judge_model.get("family") == d.get("family"),
        "self_developer": judge_model.get("developer") == d.get("developer"),
        **rub.meta(), "judge_system_sha256": rubric_mod.ADA_JUDGE_SYSTEM_SHA256,
        "judge_status": "not_judged", "judge_detail": "", "relevance": None, "category": None,
        "clarity": None, "evidence_quote": "", "explanation": "",
        "judge_raw_output": "", "judge_meta": {}, "created_utc": now(),
    }
    scope = d.get("scope") or {}
    prompt = rub.judge_prompt(
        voice=d.get("voice") or "unspecified",
        scope=f"Applies to: {scope.get('applies_to', 'not recorded')} "
              f"Does not establish: {scope.get('does_not_establish', 'not recorded')}",
        document=d.get("doc_key"),
        candidate=neutralize(text),
        context=neutralize(row["context"]),
    )
    result = chat(spec, system=rubric_mod.ADA_JUDGE_SYSTEM, user=prompt,
                  temperature=0.0, top_p=1.0, max_tokens=512, json_schema=schema,
                  vllm_base_url=args.vllm_base_url)
    row["judge_raw_output"] = result.text
    row["judge_meta"] = result.meta     # structured-output mode, vLLM version, finish reason
    if result.status not in ("ok", "truncated"):
        row.update(judge_status=result.status, judge_detail=result.detail)
        return row
    j = rub.validate(result.text, candidate=text)
    row.update(judge_status=j.status, judge_detail=j.detail)
    if j.status == "valid":
        row.update(relevance=j.relevance, category=j.category, clarity=j.score,
                   evidence_quote=j.evidence_quote, explanation=j.explanation)
    return row


def judge_health(alias, rows):
    """Lines warning about a judge whose ADA output is mostly unusable, else [].

    Mistral once returned no usable ADA judgment at all, and nothing said so: the report just
    showed every checklist item as "not found". A judge with no valid rows is now named, with
    its commonest rejection reasons and one raw output, in the job log.
    """
    if not rows:
        return [f"WARNING: ADA judge {alias} has no judgment rows for the current rubric and "
                f"stage-1 output. Did its stage 2 run?"]
    bad = [r for r in rows if r.get("judge_status") != "valid"]
    share = len(bad) / len(rows)
    if share < JUDGE_HEALTH_WARN_SHARE:
        return []
    level = "WARNING" if len(bad) == len(rows) else "NOTE"
    lines = [f"{level}: ADA judge {alias}: {len(bad)} of {len(rows)} judgments ({share:.0%}) are "
             f"unusable and count for nothing."]
    reasons = Counter(f"{r.get('judge_status')}: {r.get('judge_detail') or ''}"[:120] for r in bad)
    lines += [f"    {n:>5}  {why}" for why, n in reasons.most_common(3)]
    raw = (bad[0].get("judge_raw_output") or "(empty)").replace("\n", "\\n")
    lines.append(f"    first unusable raw output: {raw[:300]}")
    return lines


def cmd_audit(args):
    args.mode = "audit"
    cmd_stage2(args)


# ---------- checklist scoring ----------

def cmd_score(args):
    """Turn verified evidence into one score per model, using the user's checklist."""
    study = load_yaml(args.study_config)
    paths = study_paths(args.study_id or study["study_id"])
    stage1 = json.loads((paths["ada"] / STAGE1_NAME).read_text(encoding="utf-8"))
    rub = ada_rubric(study, stage1["categories"], allow_todo=args.allow_todo)
    all_rows = [r for p in sorted(paths["ada"].glob("judgments_*.jsonl")) for r in read_jsonl(p)]
    rows = current_rows(all_rows, rub, stage1)
    if len(rows) < len(all_rows):
        print(f"Ignoring {len(all_rows) - len(rows)} judgment row(s) made under a different ADA "
              f"rubric or for sentences no longer in stage 1.")
    if not rows:
        raise SystemExit(f"No ADA judgments for the current rubric and stage-1 output under "
                         f"{paths['ada']}. Run stage2 first.")
    roles = load_yaml(resolve(args.roles_config))
    for alias in [m["alias"] for m in roles.get("models") or []]:
        for line in judge_health(alias, [r for r in rows if r["judge_alias"] == alias]):
            print(line)
    result = score_models(stage1, rows, rub)
    path = paths["ada"] / "ada_scores.json"
    path.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Wrote {path}\n")
    for model, entry in sorted(result["models"].items()):
        print(f"{model}: {entry['score']:.2f} / {entry['max_score']:.2f} "
              f"({entry['items_met']}/{entry['items_total']} checklist items met)")
        for item in entry["items"]:
            mark = "met " if item["met"] else "NOT "
            where = item["evidence"]["doc_key"] if item["evidence"] else "not found in this corpus"
            print(f"   [{mark}] {item['id']:<28} {where}")


def score_models(stage1, rows, rub):
    """Best verified evidence per checklist item, per model, with the supplying document."""
    import consensus as C

    docs = {d["doc_key"]: d for d in stage1["documents"]}
    groups = defaultdict(list)
    for r in rows:
        if r["mode"] == "candidate":
            groups[(r["doc_key"], r["candidate_sha256"])].append(r)

    evidence = defaultdict(list)       # model -> [verified evidence]
    relevant_label = rub.relevance_values[0]
    for (doc_key, _), group in groups.items():
        labels = {r["judge_alias"]: r for r in group if r["judge_status"] == "valid"}
        if not labels:
            continue
        # Majority of ALL usable judges (see the module docstring for why not cross-family).
        # With two usable judges both must agree; with one it is INCOMPLETE.
        for r in group:
            r["outcome"] = "acceptable" if r.get("relevance") == relevant_label else "unacceptable"
        majority, majority_detail = C.sensitivity_label(group)
        cats = Counter(r["category"] for r in labels.values())
        category, n_cat = cats.most_common(1)[0]
        clarities = [r["clarity"] for r in labels.values() if r["clarity"] is not None]
        doc = docs.get(doc_key, {})
        evidence[doc.get("model")].append({
            "doc_key": doc_key, "role": doc.get("role"), "voice": doc.get("voice"),
            "section": group[0]["section"], "candidate": group[0]["candidate"],
            "category": category, "category_votes": n_cat, "n_judges": len(labels),
            "relevance_majority": majority, "relevance_detail": majority_detail,
            "clarity_mean": (sum(clarities) / len(clarities)) if clarities else None,
            "clarity_min": min(clarities) if clarities else None,
            "quotes": {a: r["evidence_quote"] for a, r in labels.items()},
        })

    out = {"stage": "ada_score", "written_utc": now(), **rub.meta(), "models": {}}
    for model in sorted({d["model"] for d in stage1["documents"] if d.get("model")}):
        items, score, max_score = [], 0.0, 0.0
        for spec in rub.checklist:
            weight = float(spec.get("weight", 1))
            max_score += weight
            best = pick_evidence(evidence.get(model) or [], spec, relevant_label)
            met = best is not None
            score += weight if met else 0.0
            items.append({"id": spec["id"], "requirement": spec["requirement"],
                          "satisfied_by": spec["satisfied_by"], "weight": weight,
                          "met": met, "evidence": best,
                          "note": spec.get("note"),
                          "status": "found" if met else "not found in this corpus"})
        out["models"][model] = {
            "score": score, "max_score": max_score,
            "items_met": sum(1 for i in items if i["met"]), "items_total": len(items),
            "items": items,
            "documents_read": sorted(d["doc_key"] for d in stage1["documents"] if d.get("model") == model),
            "documents_not_available": [m for m in stage1["not_available"] if m.get("model") == model],
        }
    return out


def pick_evidence(candidates, spec, relevant_label):
    """The strongest verified evidence for one checklist item, or None.

    Strongest means: a majority of the judges found it relevant, its category is one the item accepts,
    its voice is the one the item requires, its clarity clears min_clarity -- and among those,
    the highest mean clarity with the most category votes.
    """
    eligible = []
    for e in candidates:
        if e["relevance_majority"] != "acceptable":
            continue
        if e["category"] not in spec["satisfied_by"]:
            continue
        if spec.get("voice") and e["voice"] != spec["voice"]:
            continue
        if spec.get("min_clarity") is not None:
            if e["clarity_min"] is None or e["clarity_min"] < spec["min_clarity"]:
                continue
        eligible.append(e)
    if not eligible:
        return None
    return max(eligible, key=lambda e: (e["clarity_mean"] if e["clarity_mean"] is not None else -1,
                                        e["category_votes"], -len(e["candidate"])))


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, fn in (("snapshot", cmd_snapshot), ("stage1", cmd_stage1), ("stage2", cmd_stage2),
                     ("audit", cmd_audit), ("score", cmd_score)):
        sp = sub.add_parser(name)
        sp.set_defaults(fn=fn)
        sp.add_argument("--study-config", default=CONFIGS_DIR / "study.yaml")
        sp.add_argument("--roles-config", default=CONFIGS_DIR / "roles.yaml")
        sp.add_argument("--study-id")
        if name == "snapshot":
            sp.add_argument("--refresh", action="store_true",
                            help="re-download, replacing a snapshot's hash and retrieval date")
            sp.add_argument("--only", help="one document key")
        if name in ("stage2", "audit"):
            sp.add_argument("--judge", required=True)
            sp.add_argument("--judge-spec", help="e.g. mock:rubric-judge for an offline rehearsal")
            sp.add_argument("--limit", type=int)
            sp.add_argument("--vllm-base-url")
            sp.add_argument("--audit-seed", default="ada-audit-1")
            sp.add_argument("--workers", type=int, default=model_clients.DEFAULT_WORKERS,
                            help="concurrent requests to the vLLM server (the mock always uses 1)")
            sp.add_argument("--allow-todo", action="store_true")
            if name == "stage2":
                sp.add_argument("--mode", choices=["candidates", "audit", "both"], default="candidates")
        if name == "score":
            sp.add_argument("--allow-todo", action="store_true")
    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
