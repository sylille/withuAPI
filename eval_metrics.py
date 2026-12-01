"""
eval_metrics.py — 위드유톡 모델 성능평가 (정밀도 / 재현율 / F1)

골드 코퍼스(왕따방_AI학습용_박예슬검토완료.xlsx)로 아래 두 가지를 계산한다.

  [A] 모듈 A (KcELECTRA 언어폭력 탐지) — 메시지 단위 이진분류
      정답: '메시지_유해행위라벨'  1 → 양성 / 0, 0(1차) → 음성 / 검토 → 제외
      평가셋 ① 사건 내 수동확인 메시지만   ② ① + 규칙기반 1차 음성(전체 대화)
  [D] 모듈 D (주변인 행동 분류, LLM) — 방어/동조/방관 3분류 (--with-bystander 일 때만)
      정답: '주변인행동' 이 방어/동조/방관인 67건

실행 (Lightsail 서버, ~/Downloads 에서):
    source ~/python313_env/bin/activate
    python eval_metrics.py 왕따방_AI학습용_박예슬검토완료.xlsx \
        --model-dir models/stage2_domain_final
    # --quick : 약 8천 건만 추론 (보고용 ① test 분할은 그대로 나옴)
    # --only-bystander : 모듈 D만 (모듈 A 추론 생략)
    # 학습 때 분할(SEED=42)을 그대로 재현: test=WCB005 + 일반대화 15%, val=WCB003
    # 모듈 D까지 (OpenAI로 67건 전송됨 — IRB 범위 확인 후)
    python eval_metrics.py 왕따방_AI학습용_박예슬검토완료.xlsx \
        --model-dir models/stage2_domain_final --with-bystander

결과: 화면 출력 + eval_results.xlsx (요약/사건별/임계값별/혼동행렬 시트)
"""
import argparse, json, os, sys, time
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.metrics import (precision_recall_fscore_support, confusion_matrix,
                             accuracy_score, roc_auc_score, average_precision_score)


# ---------------------------------------------------------------- data
# 코퍼스의 홀자모(ㅋㅋ·ㅇㅈ·ㄹㅇ·ㅅㅂ …)는 첫가끝 자모(U+1100대, 예: ᄏ U+110F)로 저장돼 있다 (메시지 6,808개).
# 휴대폰 키보드는 호환 자모(ㅋ U+314B)를 보내므로, 실제 앱 입력과 같게 바꿔서 평가한다.
# 호환 자모를 NFKC하면 첫가끝 자모가 되므로 그 반대 표를 만든다. --raw-jamo면 바꾸지 않는다.
import unicodedata
_TO_COMPAT = {}
for _o in range(0x3131, 0x318F):
    _k = unicodedata.normalize("NFKC", chr(_o))
    if len(_k) == 1 and 0x1100 <= ord(_k) <= 0x11FF:
        _TO_COMPAT.setdefault(ord(_k), chr(_o))


def to_compat_jamo(t: str) -> str:
    return unicodedata.normalize("NFC", t).translate(_TO_COMPAT)


def load_gold(path, raw_jamo=False):
    df = pd.read_excel(path)
    df = df[df["행유형"].astype(str) == "message"].copy()
    df["내용"] = df["내용"].fillna("").astype(str)
    if not raw_jamo:
        new = df["내용"].map(to_compat_jamo)
        print(f"홀자모를 키보드 자모로 바꿈: 메시지 {int((new != df['내용']).sum()):,}개 (예: ᄏᄏ→ㅋㅋ)")
        df["내용"] = new
    lab = df["메시지_유해행위라벨"].astype(str).str.strip()
    df["y"] = np.where(lab == "1", 1, np.where(lab.isin(["0", "0(1차)"]), 0, -1))
    df["수동확인"] = lab.isin(["0", "1"])
    cb = df["사건_CB라벨"].astype(str).str.strip()
    df["y_event"] = np.where(cb == "1", 1, np.where(cb.isin(["0", "0(1차)"]), 0, -1))
    df["split"] = reproduce_split(df)
    return df


def reproduce_split(df, seed=42, bg_frac=0.15):
    """code/withu_phase0_1_data_prep.ipynb 의 event_level_split 재현 (SEED=42, test 1건/val 1건).
    학습 때와 같은 규칙: 사건_CB라벨=검토, 주변인행동 판정불가/긴 텍스트 행은 제외(quarantine)."""
    by = df["주변인행동"].astype(str).str.strip()
    q = (df["y_event"] < 0) | by.isin(["판정불가", "사건내-판정불가"]) | (by.str.len() > 8)
    clean = df[~q]
    split = pd.Series("quarantine", index=df.index)
    split[clean.index] = "domain_train"
    rng = np.random.default_rng(seed)
    ev = clean[clean["사건ID"].notna()]
    cb_events = sorted(ev.groupby("사건ID")["y_event"].max().pipe(lambda x: x[x == 1]).index)
    shuf = list(cb_events); rng.shuffle(shuf)
    split[clean.index[clean["사건ID"].isin(shuf[:1])]] = "domain_test"
    split[clean.index[clean["사건ID"].isin(shuf[1:2])]] = "domain_val"
    bg = clean[clean["사건ID"].isna()].index.to_numpy().copy(); rng.shuffle(bg)
    n = len(bg); nte = int(n * bg_frac); nva = int(n * bg_frac)
    split[bg[:nte]] = "domain_test"; split[bg[nte:nte + nva]] = "domain_val"
    return split


# ---------------------------------------------------------------- module A
def score_module_a(texts, model_dir, pos_idx, batch_size, max_len):
    import torch
    from transformers import AutoTokenizer, AutoModelForSequenceClassification
    torch.set_num_threads(max(1, (os.cpu_count() or 2) - 1))
    dev = "cuda" if torch.cuda.is_available() else "cpu"
    tok = AutoTokenizer.from_pretrained(model_dir)
    mdl = AutoModelForSequenceClassification.from_pretrained(model_dir).to(dev).eval()
    out, t0 = [], time.time()
    with torch.no_grad():
        for i in range(0, len(texts), batch_size):
            enc = tok(texts[i:i + batch_size], return_tensors="pt", truncation=True,
                      max_length=max_len, padding=True).to(dev)
            p = torch.softmax(mdl(**enc).logits, dim=-1)[:, pos_idx]
            out.append(p.cpu().numpy())
            if (i // batch_size) % 50 == 0:
                print(f"  {i + len(texts[i:i+batch_size]):>6}/{len(texts)}  ({time.time()-t0:.0f}s)", flush=True)
    return np.concatenate(out) if out else np.array([])


def binary_row(name, y, p, thr):
    yhat = (p >= thr).astype(int)
    pr, rc, f1, _ = precision_recall_fscore_support(y, yhat, average="binary", zero_division=0)
    tn, fp, fn, tp = confusion_matrix(y, yhat, labels=[0, 1]).ravel()
    row = {"평가셋": name, "임계값": thr, "n": len(y), "양성": int(y.sum()),
           "정밀도": pr, "재현율": rc, "F1": f1, "정확도": accuracy_score(y, yhat),
           "TP": tp, "FP": fp, "FN": fn, "TN": tn}
    if 0 < y.sum() < len(y):
        row["ROC-AUC"] = roc_auc_score(y, p)
        row["PR-AUC"] = average_precision_score(y, p)
    return row


# ---------------------------------------------------------------- module D
def build_bystander_cases(df, ctx_n=6):
    """서버(bystander.py _classify_inputs)와 같은 모양으로 만든다:
    맥락 = 직전 CONTEXT_TURNS(6)개, 화자 = '코드(역할)', 본문 속 이름도 '코드(역할)'로 바꾼다.
    역할은 코퍼스 '참여역할'에서, 판정할 메시지 '이전'에 가해자/피해자로 표시된 적 있으면 그 역할, 나머지는 주변인
    (서버도 그 시점까지 잡힌 가해자·피해자만 안다). 판정 대상 아이는 주변인."""
    cases = []
    for ev, g in df[df["사건ID"].notna()].groupby("사건ID", sort=False):
        g = g.reset_index(drop=True)
        names = g["발화자"].astype(str)
        roles = g["참여역할"].astype(str)
        code = {n: f"P{i:02d}" for i, n in enumerate(dict.fromkeys(names), 1)}
        order = [n for n in sorted(code, key=len, reverse=True) if len(n) >= 2]
        role = {}
        for i, r in g.iterrows():
            # 판정 대상 아이는 늘 주변인으로 둔다 (서버는 가해자·피해자가 아닌 아이만 주변인 행동을 판정한다).
            # 코퍼스에서는 앞서 가해 발화를 한 아이가 그 뒤 동조·방어로 표시된 경우가 많다.
            me = names[i]
            tag = lambda n, role=dict(role), me=me: f"{code[n]}({'주변인' if n == me else role.get(n, '주변인')})"

            def mask(t, tag=tag):
                for n in order:
                    t = t.replace(n, tag(n))
                return t
            if r["주변인행동"] in ("방어", "동조", "방관"):
                lo = max(0, i - ctx_n)
                ctx = [(tag(n), mask(t)) for n, t in zip(names[lo:i], g.loc[lo:i-1, "내용"])]
                cases.append({"event": ev, "speaker": tag(str(r["발화자"])), "target_text": mask(r["내용"]),
                              "context": ctx, "label": r["주변인행동"]})
            if roles[i] in ("가해자", "피해자"):
                role[names[i]] = roles[i]
    return cases


def run_bystander(cases, withu_root):
    sys.path.insert(0, os.path.expanduser(withu_root))
    from withu import phase4_bystander as P
    preds, reasons = [], []
    for k, e in enumerate(cases, 1):
        try:
            res = P.classify_bystander(e["context"], e["speaker"], e["target_text"])
            lab, why = (res[0], res[1] if len(res) > 1 else "") if isinstance(res, (tuple, list)) else (res, "")
        except Exception as ex:                         # 실패를 비해당으로 숨기지 않고 표시
            lab, why = "ERROR", repr(ex)
        if str(why).startswith("(error"):              # classify_bystander는 실패 시 ('비해당','(error..)') 반환
            lab = "ERROR"
        preds.append(lab); reasons.append(why)
        print(f"  {k:>2}/{len(cases)} 정답={e['label']} 예측={lab}", flush=True)
    n_err = preds.count("ERROR")
    if n_err:
        print(f"\n⚠️  {n_err}건이 LLM 오류입니다 (OPENAI_API_KEY 확인). 오류가 있으면 결과를 인용하지 마세요.")
        print("   ", {r for p, r in zip(preds, reasons) if p == "ERROR"})
    return preds, reasons


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("xlsx")
    ap.add_argument("--model-dir", default="models/stage2_domain_final")
    ap.add_argument("--pos-idx", type=int, default=1, help="유해(양성) 클래스 인덱스")
    ap.add_argument("--thresholds", default="0.5,0.75,0.85",
                    help="쉼표 구분. 첫 값이 주 보고값(서버 TOX_THRESHOLD=0.5)")
    ap.add_argument("--batch-size", type=int, default=64)
    ap.add_argument("--max-len", type=int, default=128)
    ap.add_argument("--quick", action="store_true",
                    help="test 분할 + 사건 내 수동확인 메시지만 추론 (약 8천 건). ④·학습 분할은 건너뜀")
    ap.add_argument("--with-bystander", action="store_true")
    ap.add_argument("--only-bystander", action="store_true", help="모듈 A를 건너뛰고 모듈 D만 (--with-bystander 포함)")
    ap.add_argument("--withu-root", default="~/Downloads")
    ap.add_argument("--raw-jamo", action="store_true", help="코퍼스의 첫가끝 자모(ᄏ)를 그대로 둔다 (예전 결과 재현용)")
    ap.add_argument("--out", default="eval_results.xlsx")
    a = ap.parse_args()
    if a.only_bystander:
        a.with_bystander = True

    thrs = [float(t) for t in a.thresholds.split(",")]
    meta = Path(a.model_dir) / "eval_metrics.json"
    if meta.exists():
        t = json.loads(meta.read_text()).get("threshold")
        if t is not None and round(t, 4) not in [round(x, 4) for x in thrs]:
            thrs.append(float(t)); print(f"eval_metrics.json 임계값 {t:.4f} 도 함께 보고")
    main_thr = thrs[0]

    df = load_gold(a.xlsx, a.raw_jamo)
    sheets = {}
    if not a.only_bystander:
        sheets = module_a(a, df, thrs, main_thr)
    run_d(a, df, sheets)


def module_a(a, df, thrs, main_thr):
    ev = df[df["y"] >= 0].copy()
    if a.quick:
        ev = ev[(ev["split"] == "domain_test") | ev["수동확인"]].copy()
    print(f"메시지 {len(df):,}  /  평가 대상 {len(ev):,} (검토 {int((df['y']<0).sum())}건 제외)")
    print(f"모듈 A 추론: {a.model_dir}")
    ev["p"] = score_module_a(ev["내용"].tolist(), a.model_dir, a.pos_idx, a.batch_size, a.max_len)

    test_ev = sorted(df.loc[df["split"] == "domain_test", "사건ID"].dropna().unique())
    val_ev = sorted(df.loc[df["split"] == "domain_val", "사건ID"].dropna().unique())
    print(f"학습 분할 재현: test 사건 {test_ev}, val 사건 {val_ev}")
    te = ev[ev["split"] == "domain_test"]
    tr = ev[ev["split"] == "domain_train"]
    # (이름, 데이터, 정답열)
    sets = [("① test 분할 — 메시지 유해라벨 [주 보고]", te, "y"),
            ("② test 분할 — 사건맥락 라벨(학습 라벨)", te[te["y_event"] >= 0], "y_event"),
            ("③ 전체 사건 내 수동확인 — 메시지 유해라벨", ev[ev["수동확인"]], "y"),
            ("④ 전체 대화 — 메시지 유해라벨", ev, "y"),
            ("(참고) 학습 분할 — 메시지 유해라벨", tr, "y")]
    if a.quick:
        sets = sets[:3]
    summary = [binary_row(n, d[c].values, d["p"].values, main_thr) for n, d, c in sets]
    sweep = [binary_row(n, d[c].values, d["p"].values, t) for n, d, c in sets for t in thrs]
    per_event = []
    for eid, g in ev[ev["사건ID"].notna()].groupby("사건ID"):
        r = binary_row(eid, g["y"].values, g["p"].values, main_thr)
        r["hold-out"] = "test" if eid in test_ev else ("val" if eid in val_ev else "학습")
        per_event.append(r)
    # 사건 밖 일반 대화의 오탐률
    bg = ev[ev["사건ID"].isna()]
    fpr_bg = float((bg["p"] >= main_thr).mean()) if len(bg) else float("nan")

    cols = ["평가셋", "임계값", "n", "양성", "정밀도", "재현율", "F1", "정확도", "TP", "FP", "FN", "TN", "ROC-AUC", "PR-AUC"]
    fmt = lambda d: pd.DataFrame(d).reindex(columns=[c for c in cols + ["hold-out"] if c in pd.DataFrame(d).columns])
    pd.set_option("display.width", 200); pd.set_option("display.float_format", "{:.3f}".format)
    print(f"\n===== 모듈 A — 메시지 단위 (임계값 {main_thr}) =====")
    print(fmt(summary).to_string(index=False))
    print(f"\n사건 밖 일반 대화 {len(bg):,}건 중 유해 판정 비율(오탐률): {fpr_bg:.2%}")
    print("\n----- 임계값별 -----"); print(fmt(sweep).to_string(index=False))
    print("\n----- 사건별 (WEX/WRV는 양성 0건이라 재현율 없음, FP만 의미 있음) -----")
    print(fmt(per_event).to_string(index=False))
    print("\n※ ①②만 학습에 쓰이지 않은 데이터입니다. ③④에는 학습 사건(WCB001·002·004)이 섞여 있어 낙관적인 값입니다.")

    return {"모듈A_요약": fmt(summary), "모듈A_임계값별": fmt(sweep), "모듈A_사건별": fmt(per_event)}


def run_d(a, df, sheets):
    if a.with_bystander:
        cases = build_bystander_cases(df)
        print(f"\n===== 모듈 D — 주변인 행동 {len(cases)}건 =====")
        preds, reasons = run_bystander(cases, a.withu_root)
        y = [c["label"] for c in cases]; L = ["방어", "동조", "방관"]
        pr, rc, f1, n = precision_recall_fscore_support(y, preds, labels=L, zero_division=0)
        mp, mr, mf, _ = precision_recall_fscore_support(y, preds, labels=L, average="macro", zero_division=0)
        dtab = pd.DataFrame({"클래스": L + ["macro 평균"], "정밀도": list(pr) + [mp],
                             "재현율": list(rc) + [mr], "F1": list(f1) + [mf], "n": list(n) + [len(y)]})
        acc = accuracy_score(y, preds)
        print(dtab.to_string(index=False)); print(f"정확도 {acc:.3f}")
        allL = L + sorted(set(preds) - set(L))
        cm = pd.DataFrame(confusion_matrix(y, preds, labels=allL), index=[f"정답_{l}" for l in allL],
                          columns=[f"예측_{l}" for l in allL])
        print(cm)
        sheets["모듈D_요약"] = dtab
        sheets["모듈D_혼동행렬"] = cm.reset_index()
        sheets["모듈D_사례"] = pd.DataFrame([{**c, "context": " / ".join(f"{a}: {b}" for a, b in c["context"]), "예측": p, "이유": r}
                                           for c, p, r in zip(cases, preds, reasons)])

    with pd.ExcelWriter(a.out) as w:
        for k, v in sheets.items():
            v.to_excel(w, sheet_name=k, index=False)
    print(f"\n저장: {a.out}")


if __name__ == "__main__":
    main()
