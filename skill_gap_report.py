#!/usr/bin/env python3
"""Skill-gap report: which skills do the roles I'm targeting ask for, and which of them does my résumé not show?

Reads the collected roles (external_jobs.json) that the apply step would consider — remote, open to India,
a core engineering title — and counts, per skill, how many job descriptions mention it. The same patterns are
run over my résumé + profile; a skill the roles want that the profile never mentions is a gap.

Keyword-based on purpose (free, repeatable, explainable): a mention can be a nice-to-have, and a skill I have
but never wrote down shows up as a gap — which is itself worth fixing on the résumé.

    python skill_gap_report.py            # writes SKILL_GAP.md
"""
import os
import re
import sys
import json
import collections

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

I = re.I
# (group, skill, pattern, flags). Case-sensitive patterns are for words that are also plain English ("Go", "React").
SKILLS = [
    ("Languages", "Python", r"\bpython\b", I),
    ("Languages", "Go", r"\bgolang\b|(?<![A-Za-z])Go(?=\s*(?:[,/)]|or\b|and\b|developer|engineer|services|microservices|"
                        r"code|programming|language))|(?:Python|Java|Rust|C\+\+|TypeScript|Kotlin|Scala|Node(?:\.js)?)\s*(?:,|/|or|and)\s*Go\b", 0),
    ("Languages", "Java", r"\bjava\b(?!script)", I),
    ("Languages", "TypeScript", r"\btypescript\b", I),
    ("Languages", "JavaScript", r"\bjavascript\b", I),
    ("Languages", "Node.js", r"\bnode\.?js\b|\bnestjs\b", I),
    ("Languages", "Rust", r"\brust\b", I),
    ("Languages", "C++", r"c\+\+", I),
    ("Languages", "Scala", r"\bscala\b", I),
    ("Languages", "Kotlin", r"\bkotlin\b", I),
    ("Languages", "SQL", r"\bsql\b", I),
    ("Web / backend", "React", r"\bReact(?:\.js|JS)?\b", 0),
    ("Web / backend", "Next.js", r"\bnext\.?js\b", I),
    ("Web / backend", "FastAPI", r"\bfastapi\b", I),
    ("Web / backend", "Django", r"\bdjango\b", I),
    ("Web / backend", "Flask", r"\bflask\b", I),
    ("Web / backend", "GraphQL", r"\bgraphql\b", I),
    ("Web / backend", "gRPC", r"\bgrpc\b", I),
    ("Web / backend", "Microservices", r"\bmicro-?services?\b", I),
    ("Web / backend", "Distributed systems", r"\bdistributed systems?\b", I),
    ("Web / backend", "System design", r"\bsystem design\b|\bsystems? architecture\b", I),
    ("Data stores", "PostgreSQL", r"\bpostgres(?:ql)?\b", I),
    ("Data stores", "Redis", r"\bredis\b", I),
    ("Data stores", "MongoDB", r"\bmongo(?:db)?\b", I),
    ("Data stores", "Elasticsearch", r"\belastic\s*search\b|\bopensearch\b", I),
    ("Data stores", "Vector databases", r"\bvector (?:db|database|store|search)s?\b|\bpinecone\b|\bweaviate\b|\bqdrant\b|"
                                        r"\bmilvus\b|\bpgvector\b|\bchroma\b|\bfaiss\b", I),
    ("Data", "Spark", r"\bspark\b|\bpyspark\b", I),
    ("Data", "Kafka", r"\bkafka\b", I),
    ("Data", "Airflow", r"\bairflow\b", I),
    ("Data", "dbt", r"\bdbt\b", I),
    ("Data", "Snowflake", r"\bsnowflake\b", I),
    ("Data", "BigQuery", r"\bbigquery\b", I),
    ("Data", "Databricks", r"\bdatabricks\b", I),
    ("Data", "ETL / data pipelines", r"\betl\b|\belt\b|\bdata pipelines?\b", I),
    ("Cloud / infra", "AWS", r"\baws\b|\bamazon web services\b", I),
    ("Cloud / infra", "GCP", r"\bgcp\b|\bgoogle cloud\b", I),
    ("Cloud / infra", "Azure", r"\bazure\b", I),
    ("Cloud / infra", "Kubernetes", r"\bkubernetes\b|\bk8s\b", I),
    ("Cloud / infra", "Docker", r"\bdocker\b|\bcontaineri[sz]", I),
    ("Cloud / infra", "Terraform / IaC", r"\bterraform\b|\binfrastructure as code\b|\bpulumi\b", I),
    ("Cloud / infra", "CI/CD", r"\bci\s*/\s*cd\b|\bcontinuous (?:integration|delivery|deployment)\b|\bgithub actions\b", I),
    ("Cloud / infra", "Observability", r"\bobservability\b|\bprometheus\b|\bgrafana\b|\bdatadog\b|\bopentelemetry\b", I),
    ("Cloud / infra", "Linux", r"\blinux\b", I),
    ("Cloud / infra", "On-call / incident response", r"\bon-?call\b|\bincident (?:response|management)\b|\bsre\b", I),
    ("LLM / agents", "LLMs", r"\bllms?\b|\blarge language models?\b", I),
    ("LLM / agents", "RAG", r"\brag\b|\bretrieval[- ]augmented\b", I),
    ("LLM / agents", "Agents / agentic", r"\bagentic\b|\bai agents?\b|\bmulti-?agent\b|\bagent (?:framework|orchestration|systems?)\b", I),
    ("LLM / agents", "LangChain", r"\blangchain\b", I),
    ("LLM / agents", "LangGraph", r"\blanggraph\b", I),
    ("LLM / agents", "LlamaIndex", r"\bllama\s*index\b", I),
    ("LLM / agents", "Prompt engineering", r"\bprompt(?:ing| engineering| design)\b", I),
    ("LLM / agents", "Evals", r"\bevals?\b|\bevaluation (?:framework|pipeline|harness)s?\b|\bllm-as-(?:a-)?judge\b", I),
    ("LLM / agents", "Fine-tuning", r"\bfine-?tun(?:e|ing|ed)\b|\blora\b|\bpeft\b", I),
    ("LLM / agents", "RLHF / post-training", r"\brlhf\b|\bpost-?training\b|\bdpo\b|\breinforcement learning\b", I),
    ("LLM / agents", "Embeddings", r"\bembeddings?\b", I),
    ("LLM / agents", "MCP", r"\bmcp\b|\bmodel context protocol\b", I),
    ("LLM / agents", "OpenAI / Anthropic APIs", r"\bopenai\b|\banthropic\b|\bclaude\b|\bgpt-?\d", I),
    ("LLM / agents", "Inference / serving", r"\bvllm\b|\btensorrt\b|\btriton\b|\binference (?:optimi[sz]ation|serving|engine)\b|"
                                            r"\bmodel serving\b", I),
    ("ML", "PyTorch", r"\bpytorch\b|\btorch\b", I),
    ("ML", "TensorFlow", r"\btensorflow\b|\bkeras\b", I),
    ("ML", "Hugging Face", r"\bhugging\s*face\b|\btransformers library\b", I),
    ("ML", "MLOps", r"\bmlops\b|\bllmops\b|\bmlflow\b|\bkubeflow\b|\bsagemaker\b|\bvertex ai\b", I),
    ("ML", "Computer vision", r"\bcomputer vision\b|\bopencv\b|\bimage (?:recognition|classification|segmentation)\b", I),
    ("ML", "NLP", r"\bnlp\b|\bnatural language processing\b", I),
    ("ML", "Speech / voice", r"\bspeech\b|\bvoice\b|\basr\b|\btts\b|\btext-to-speech\b", I),
    ("ML", "Recommender / ranking", r"\brecommend(?:er|ation) systems?\b|\branking\b|\bpersonali[sz]ation\b", I),
    ("ML", "Statistics / A-B testing", r"\bstatistic(?:s|al)\b|\ba/b test", I),
    ("Ways of working", "Customer-facing", r"\bcustomer-facing\b|\bclient-facing\b|\bwork(?:ing)? (?:directly )?with customers\b|"
                                           r"\bstakeholders?\b", I),
    ("Ways of working", "Startup / 0-to-1", r"\b0\s*(?:->|to)\s*1\b|\bzero to one\b|\bearly-stage\b|\bfounding\b", I),
]
_COMPILED = [(grp, name, re.compile(p, fl)) for grp, name, p, fl in SKILLS]


def main():
    import gh_fastpath as g
    import gh_filler as f
    import apply_with_browser_use as a

    store = json.load(open(os.path.join(HERE, "external_jobs.json")))
    roles, seen = [], set()
    for r in store:
        t, loc, d = r.get("title") or "", r.get("location") or "", r.get("description") or ""
        key = ((r.get("company") or "").lower(), t.lower())
        if (key in seen or not d or not f._CORE.search(t) or f._NON_IC.search(t) or not f._REMOTE_LOC.search(loc)
                or g.india_open_role(loc, t) is False):
            continue
        seen.add(key)
        roles.append(r)
    ai_rx = re.compile(r"\bai\b|\bml\b|machine learning|llm|data scien|applied|deep learning|nlp|generative|agentic|"
                       r"computer vision|forward.?deploy", I)
    ai_roles = [r for r in roles if ai_rx.search(r.get("title") or "")]

    cfg = a.load_config()
    me = a.build_candidate_profile(cfg)        # résumé text + profile + the additional skills the candidate confirmed
    have = {name for _, name, rx in _COMPILED if rx.search(me)}

    def counts(rs):
        c, ex = collections.Counter(), collections.defaultdict(list)
        for r in rs:
            d = re.sub(r"<[^>]+>", " ", r.get("description") or "")
            for _, name, rx in _COMPILED:
                if rx.search(d):
                    c[name] += 1
                    if len(ex[name]) < 4 and r.get("company") not in ex[name]:
                        ex[name].append(r.get("company"))
        return c, ex

    c_all, ex_all = counts(roles)
    c_ai, _ = counts(ai_roles)
    n, n_ai = len(roles), max(len(ai_roles), 1)
    group = {name: grp for grp, name, _ in _COMPILED}
    pct = lambda k, cnt, tot: f"{100 * cnt.get(k, 0) / tot:.0f}%"

    gaps = [k for k, _ in c_all.most_common() if k not in have and c_all[k] / n >= 0.05]
    strengths = [k for k, _ in c_all.most_common() if k in have and c_all[k] / n >= 0.05]

    L = ["# Skill-gap report", "",
         f"Roles analysed: **{n}** (remote, open to India, core engineering titles, collected job descriptions), "
         f"of which **{len(ai_roles)}** are AI/ML-titled. Keyword-based: a mention can be a nice-to-have, and a skill you "
         f"have but never wrote down shows up as a gap (fix the résumé wording then).", "",
         "## Asked for, but not shown in your résumé / profile", "",
         "| skill | area | all roles | AI/ML roles | e.g. |", "|---|---|---|---|---|"]
    for k in gaps:
        L.append(f"| **{k}** | {group[k]} | {pct(k, c_all, n)} ({c_all[k]}) | {pct(k, c_ai, n_ai)} | {', '.join(map(str, ex_all[k]))} |")
    L += ["", "## Asked for, and already on your résumé / profile", "",
          "| skill | area | all roles | AI/ML roles |", "|---|---|---|---|"]
    for k in strengths:
        L.append(f"| {k} | {group[k]} | {pct(k, c_all, n)} ({c_all[k]}) | {pct(k, c_ai, n_ai)} |")
    try:
        q = json.load(open(g.QUESTIONS_FILE, encoding="utf-8"))
        asked = [e["question"] for e in q.values() if e.get("answer") in (None, "", [])
                 and re.search(r"experience|years|proficien|familiar|worked with|built", e.get("question", ""), I)]
    except (OSError, ValueError):
        asked = []
    if asked:
        L += ["", "## Skills application forms asked about that your profile could not answer", ""]
        L += [f"- {x[:150]}" for x in asked[:15]]
    out = os.path.join(HERE, "SKILL_GAP.md")
    open(out, "w", encoding="utf-8").write("\n".join(L) + "\n")
    print(f"{n} roles ({len(ai_roles)} AI/ML) -> {out}")
    print("top gaps:", [(k, pct(k, c_all, n)) for k in gaps[:12]])
    print("top strengths:", [(k, pct(k, c_all, n)) for k in strengths[:12]])


if __name__ == "__main__":
    main()
