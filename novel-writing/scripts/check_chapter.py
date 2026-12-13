#!/usr/bin/env python3
"""Chapter length and surface checks. Zero dependencies, deterministic.
Usage: check_chapter.py chapter.md [--min 2000] [--max 4000] [--strict]
Counts: CJK characters, non-whitespace characters, paragraphs,
dialogue ratio (text inside 「」『』“”), AI-cliche hits, repeated sentences.
Exit 0 ok, 1 out of range / strict warnings, 2 unreadable.
"""
import re, sys
from collections import Counter
CLICHES=["不禁","緩緩地","眼中閃過一絲","心中湧起一股","嘴角微微上揚","深吸一口氣","不由自主地","彷彿整個世界"]
CJK=re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
DIALOGUE=re.compile(r"「([^」]*)」|『([^』]*)』|“([^”]*)”")
SENTENCE=re.compile(r"[^。！？!?…\n]{6,}[。！？!?…]")

def analyze(text):
    cjk=len(CJK.findall(text))
    nonspace=len(re.sub(r"\s","",text))
    paras=[p for p in re.split(r"\n\s*\n",text.strip()) if p.strip()]
    dialogue=sum(len(CJK.findall("".join(g for g in m.groups() if g))) for m in DIALOGUE.finditer(text))
    ratio=round(dialogue/cjk,3) if cjk else 0.0
    cliches={c:text.count(c) for c in CLICHES if text.count(c)}
    sents=[re.sub(r"\s","",s) for s in SENTENCE.findall(text)]
    repeated={s:c for s,c in Counter(sents).items() if c>1}
    return {"cjk_chars":cjk,"nonspace_chars":nonspace,"paragraphs":len(paras),
            "dialogue_cjk_chars":dialogue,"dialogue_ratio":ratio,
            "cliche_hits":cliches,"repeated_sentences":repeated}

def main(argv=None):
    argv=sys.argv[1:] if argv is None else argv
    strict="--strict" in argv; argv=[a for a in argv if a!="--strict"]
    lo=hi=None; files=[]; i=0
    while i<len(argv):
        if argv[i]=="--min" and i+1<len(argv): lo=int(argv[i+1]); i+=2
        elif argv[i]=="--max" and i+1<len(argv): hi=int(argv[i+1]); i+=2
        else: files.append(argv[i]); i+=1
    if len(files)!=1:
        print("usage: check_chapter.py chapter.md [--min N] [--max N] [--strict]"); return 2
    try: text=open(files[0],encoding="utf-8").read()
    except Exception as e: print(f"FATAL unreadable: {e}"); return 2
    r=analyze(text); warn=[]
    print(f"cjk_chars: {r['cjk_chars']}")
    print(f"nonspace_chars: {r['nonspace_chars']}")
    print(f"paragraphs: {r['paragraphs']}")
    print(f"dialogue_ratio: {r['dialogue_ratio']}")
    if lo is not None and r['cjk_chars']<lo: warn.append(f"below min {lo} by {lo-r['cjk_chars']}")
    if hi is not None and r['cjk_chars']>hi: warn.append(f"above max {hi} by {r['cjk_chars']-hi}")
    for c,n in r['cliche_hits'].items(): warn.append(f"cliche {c} x{n}")
    for s,n in r['repeated_sentences'].items(): warn.append(f"repeated sentence x{n}: {s[:40]}")
    for w in warn: print("WARN",w)
    print(f"result: {len(warn)} warning")
    return 1 if warn and (strict or lo is not None or hi is not None) and any('min' in w or 'max' in w for w in warn) or (strict and warn) else 0

if __name__=="__main__": sys.exit(main())
