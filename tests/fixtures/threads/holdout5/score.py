"""Offline regression scorer. Standard library only, Python 3.9+."""
import argparse
from collections import Counter
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent
CATEGORIES = {"OUT", "AVAILABILITY_REQUEST", "PURCHASE", "DELIVERY", "PRICE", "OTHER_DEMAND"}


def read_rows(path):
    with path.open(encoding="utf-8-sig") as f:
        return [json.loads(line) for line in f if line.strip()]


def index(rows, label="input", check_labels=True):
    result = {}
    for pos, row in enumerate(rows, 1):
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            raise ValueError(f"{label} row {pos}: missing string id")
        key = row["id"]
        if not key or key in result:
            raise ValueError(f"{label} row {pos}: empty or duplicate id")
        if check_labels:
            cat = row.get("category")
            drugs = row.get("drugs")
            if not isinstance(cat, str) or cat not in CATEGORIES:
                raise ValueError(f"{label} row {pos}: invalid category")
            if not isinstance(drugs, list) or any(not isinstance(d,str) or not d.strip() for d in drugs):
                raise ValueError(f"{label} row {pos}: drugs must be a list of names")
            if len(drugs) != len(set(drugs)) or (cat=="OUT" and drugs):
                raise ValueError(f"{label} row {pos}: duplicated names or mentions credited to OUT")
        result[key] = row
    return result


def validate(gold, pred):
    diff = set(gold) ^ set(pred)
    if diff:
        raise ValueError(f"IDs mismatch, missing={len(set(gold)-set(pred))}, extra={len(set(pred)-set(gold))}")


def ratio(n, d):
    return round(100*n/d, 2) if d else None


def metrics(gold, pred):
    validate(gold, pred)
    tp=fp=fn=tn=cat_ok=brands_ok=0
    wrong=[]
    mentions=Counter()
    kinds=Counter()
    for key, row in gold.items():
        guess = pred[key]
        c, g = row["category"], guess["category"]
        if g!="OUT":
            mentions.update(guess["drugs"])
            kinds[g]+=1
        if c!="OUT" and g!="OUT":
            tp+=1
        elif c=="OUT" and g!="OUT":
            fp+=1
        elif c!="OUT":
            fn+=1
        else:
            tn+=1
        if c!="OUT":
            cat_ok += int(c==g)
            brands_ok += int(g!="OUT" and set(row["drugs"])==set(guess["drugs"]))
        if c!=g or set(row["drugs"])!=set(guess["drugs"]):
            wrong.append({"id":key, "group":row["case"],"expected":c,"actual":g,
                          "names_match":set(row["drugs"])==set(guess["drugs"])})
    return {"tp":tp, "fp":fp, "fn":fn, "tn":tn, "precision_pct":ratio(tp,tp+fp),
            "recall_pct":ratio(tp,tp+fn), "f1_pct":ratio(2*tp,2*tp+fp+fn),
            "category_accuracy_on_gold_demand_pct":ratio(cat_ok,tp+fn),
            "exact_drug_set_on_gold_demand_pct":ratio(brands_ok,tp+fn),
            "posts_in_report":tp+fp,"by_category":dict(kinds), "by_drug":dict(mentions),
            "errors":wrong}


def run(gold, pred):
    result={"total":metrics(gold,pred)}
    for lang in ("ru","ka","en"):
        group={k:v for k,v in gold.items() if v["language"]==lang}
        result[lang]=metrics(group,{k:pred[k] for k in group})
        result[lang].pop("errors")
    return result


def self_test(gold):
    perfect=run(gold,gold)
    overall=perfect["total"]
    assert len(gold)==72 and overall["tp"]==overall["tn"]==36
    assert overall["f1_pct"]==100 and sum(overall["by_drug"].values())==39
    assert all(perfect[l]["tp"]==perfect[l]["tn"]==12 for l in ("ru","ka","en"))
    sample={k:dict(v) for k,v in gold.items()}
    yes=[k for k in sample if sample[k]["category"]!="OUT"]
    no=next(k for k in sample if sample[k]["category"]=="OUT")
    sample[yes[0]]=dict(category="OUT",drugs=[])
    sample[no]=dict(category="PRICE",drugs=["ozempic"])
    sample[yes[1]]=dict(category="OTHER_DEMAND",drugs=[])
    r=run(gold,sample)["total"]
    assert (r["tp"],r["tn"],r["fp"],r["fn"])==(35,35,1,1)
    assert r["precision_pct"]==r["recall_pct"]==r["f1_pct"]==97.22
    assert r["category_accuracy_on_gold_demand_pct"]==94.44 and len(r["errors"])==3
    invalid=[list(gold.values())[1:],list(gold.values())+[gold[no]],
             [dict(id=no,category="OUT",drugs=["ozempic"])],
             [dict(id=no,category="PRICE",drugs=["a","a"])]]
    for bad in invalid:
        try:
            run(gold,index(bad))
        except ValueError:
            pass
        else:
            raise AssertionError("bad input accepted")
    print("PASS: scorer self-test only. 72 synthetic posts, 36 counted, 39 mentions. No classifier executed.")


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("predictions",nargs="?",type=Path)
    parser.add_argument("--self-test",action="store_true")
    parser.add_argument("--output",type=Path)
    args=parser.parse_args()
    gold=index(read_rows(ROOT/"expected.jsonl"),"expected")
    cases=index(read_rows(ROOT/"cases.jsonl"),"cases",False)
    validate(gold,cases)
    if args.self_test:
        self_test(gold)
        return
    if not args.predictions:
        parser.error("specify predictions.jsonl or --self-test")
    pred=index(read_rows(args.predictions),"predictions")
    result=run(gold,pred)
    report=json.dumps(result,ensure_ascii=False,indent=2)
    if args.output:
        if args.output.resolve() in {ROOT/"cases.jsonl", ROOT/"expected.jsonl", args.predictions.resolve(),Path(__file__).resolve()}:
            parser.error("use a different path for output")
        args.output.write_text(report+"\n",encoding="utf-8")
    print(report)


if __name__=="__main__":
    try:
        main()
    except (ValueError,OSError) as e:
        sys.exit(f"Invalid input: {e}")
