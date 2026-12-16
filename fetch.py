"""大企業の本当の税率：EDINET API（金融庁）で直近1年に提出された有価証券報告書のXBRL（CSV）から、
連結の税引前当期純利益と、法人税・住民税及び事業税（当期分）・法人税等の支払額（キャッシュ・フロー）を取り出し、利益に対する割合を比べる。
必要：EDINET API のキー（無料登録）を環境変数 EDINET_API_KEY に設定（有報で見る会社の実態 と同じキー）。"""
import csv
import datetime as dt
import io
import os
import re
from collections import defaultdict

from lib import oc

API = "https://api.edinet-fsa.go.jp/api/v2"
CODELIST = "https://disclosure2dl.edinet-fsa.go.jp/searchdocument/codelist/Edinetcode.zip"
KEY = os.environ.get("EDINET_API_KEY", "")
DAYS = int(os.environ.get("YUHO_DAYS", "380"))
MIN_PROFIT = 1e10   # 税引前利益100億円以上
EXEMPT = r"国際協力銀行|日本政策投資銀行|日本政策金融公庫|商工組合中央金庫|住宅金融支援機構|預金保険機構|日本銀行"   # 法人税がかからない政府系の機関
ELEM = {  # 要素名（末尾一致）→ 項目。日本基準と IFRS
    "pre": ["jppfs_cor:IncomeBeforeIncomeTaxes", "jpigp_cor:ProfitLossBeforeTaxIFRS"],
    "cur": ["jppfs_cor:IncomeTaxesCurrent"],                            # 法人税、住民税及び事業税（当期分）
    "tot": ["jppfs_cor:IncomeTaxes", "jpigp_cor:IncomeTaxExpenseIFRS"],  # 法人税等（合計、繰延税金を含む）
    "paid": ["jppfs_cor:IncomeTaxesPaidOpeCF", "jpigp_cor:IncomeTaxesPaidOpeCFIFRS", "jpigp_cor:IncomeTaxesRefundPaidOpeCFIFRS"],
    "sales": ["jppfs_cor:NetSales", "jpigp_cor:RevenueIFRS", "jpcrp_cor:NetSalesSummaryOfBusinessResults", "jpcrp_cor:RevenueIFRSSummaryOfBusinessResults"],
}


def industries():
    files = oc.unzip(oc.get(CODELIST, timeout=300))
    b = next(v for k, v in files.items() if k.lower().endswith(".csv"))
    rows = list(csv.reader(io.StringIO(oc.decode(b))))
    hi = next(i for i, r in enumerate(rows[:5]) if any("ＥＤＩＮＥＴコード" in c or "EDINETコード" in c for c in r))
    h = rows[hi]
    ic = next(i for i, x in enumerate(h) if "ＥＤＩＮＥＴコード" in x or "EDINETコード" in x)
    ii = next(i for i, x in enumerate(h) if "業種" in x)
    return {r[ic]: r[ii] for r in rows[hi + 1:] if len(r) > ii}


def doc_list():
    docs, d = {}, dt.date.today()
    for i in range(DAYS):
        day = (d - dt.timedelta(days=i)).isoformat()
        j = oc.get(API + "/documents.json", params={"date": day, "type": 2, "Subscription-Key": KEY}, as_json=True)
        oc.check(str(j.get("metadata", {}).get("status")) in ("200", ""), "EDINET APIエラー: %s" % j.get("metadata"))
        for x in j.get("results") or []:
            if x.get("docTypeCode") == "120" and x.get("ordinanceCode") == "010" and x.get("csvFlag") == "1" and x.get("withdrawalStatus") == "0":
                e = x["edinetCode"]
                if e not in docs or x["submitDateTime"] > docs[e]["submitDateTime"]:
                    docs[e] = x
    return docs


def values(doc_id):
    b = oc.get(API + "/documents/" + doc_id, params={"type": 5, "Subscription-Key": KEY}, cache="edinet/%s.zip" % doc_id, timeout=300)
    out, nonc = {}, {}
    for name, data in oc.unzip(b).items():
        if not name.endswith(".csv") or "jpcrp" not in name:
            continue
        try:
            text = data.decode("utf-16")
        except UnicodeDecodeError:
            text = oc.decode(data)
        for r in csv.reader(io.StringIO(text), delimiter="\t"):
            if len(r) < 9:
                continue
            el, ctx, val = r[0], r[2], r[8]
            if ctx not in ("CurrentYearDuration", "CurrentYearDuration_NonConsolidatedMember"):
                continue
            for k, els in ELEM.items():
                if el in els:
                    v = oc.num(val)
                    if v is None:
                        continue
                    tgt = out if ctx == "CurrentYearDuration" else nonc
                    tgt.setdefault(k, v)
    if "pre" not in out:          # 連結のない会社は単体
        out = nonc
        out["single"] = True
    return out


def run():
    oc.check(KEY, "EDINET_API_KEY が設定されていません（有報で見る会社の実態と同じ無料キーを設定してください）")
    ind = industries()
    docs = doc_list()
    oc.check(len(docs) > 2500, "有価証券報告書が少なすぎます(%d)" % len(docs))
    rows = []
    for n, (e, x) in enumerate(docs.items()):
        try:
            v = values(x["docID"])
        except oc.DataError as err:
            oc.log("skip", e, err)
            continue
        if n % 200 == 0:
            oc.log("docs", n, len(docs))
        pre = v.get("pre")
        if not pre or pre < MIN_PROFIT:
            continue
        name = x.get("filerName", "")
        if re.search(EXEMPT, name):
            continue
        ifrs = v.get("cur") is None
        tax = v.get("tot") if ifrs else v.get("cur")
        if tax is None:
            continue
        rows.append({"name": name, "name_url": "https://disclosure2.edinet-fsa.go.jp/WZEK0040.aspx?" + x["docID"],
                     "ind": ind.get(e, ""), "period": (x.get("periodEnd") or "")[:7], "pre": pre / 1e8, "cur": tax / 1e8,
                     "rate": tax / pre, "paid_rate": abs(v["paid"]) / pre if v.get("paid") is not None else None,
                     "ifrs": ifrs, "single": bool(v.get("single")),
                     "basis": ("IFRS（法人所得税費用の合計・繰延税金を含む）" if ifrs else "日本基準（法人税、住民税及び事業税）") + ("・単体" if v.get("single") else "")})
    oc.check(len(rows) > 300, "税引前利益100億円以上の会社が少なすぎます(%d)" % len(rows))
    jg = [r for r in rows if not r["ifrs"] and not r["single"]]   # 連結の数字が取れない会社（米国基準など）は単体と連結を比べることになるので除く
    low = sorted([r for r in jg if r["rate"] >= 0], key=lambda r: r["rate"])
    refund = sorted([r for r in jg if r["rate"] < 0], key=lambda r: r["rate"])
    ifrs_rows = sorted([r for r in rows if r["ifrs"]], key=lambda r: r["rate"])
    paid = sorted([r for r in rows if r["paid_rate"] is not None], key=lambda r: r["paid_rate"])
    agg = defaultdict(lambda: [0.0, 0.0, 0])
    for r in low:
        a = agg[r["ind"]]; a[0] += r["cur"]; a[1] += r["pre"]; a[2] += 1
    irows = sorted([{"ind": k, "rate": v[0] / v[1], "n": v[2], "pre": v[1]} for k, v in agg.items() if v[2] >= 3 and v[1] > 0], key=lambda r: r["rate"])
    allr = sum(r["cur"] for r in low) / sum(r["pre"] for r in low)
    meth = ("EDINETに直近%d日間に提出された有価証券報告書（訂正を除く最新）のXBRLから、連結の税引前当期純利益と、"
            "日本基準の会社は損益計算書の『法人税、住民税及び事業税』（その年の所得にかかる税。繰延税金の調整＝法人税等調整額は含まない）を取り出し、割合を計算しました。"
            "IFRSの会社は本表に当期分だけの税額がないため、繰延税金を含む『法人所得税費用』を別のタブに分けています。"
            "税引前利益が100億円以上の会社が対象。政府系の非課税の機関と、連結の数字がXBRLにない会社（米国会計基準の会社など）は除いています。"
            "法定実効税率（約30%%）より低くなる理由には、繰越欠損金、研究開発税制などの税額控除、海外子会社の利益、受取配当の非課税などがあり、違法を意味しません。" % DAYS)
    meth_en = "Current income tax (JGAAP) / consolidated pre-tax profit from annual securities reports filed in the last %d days; companies with pre-tax profit ≥ JPY 10bn. IFRS filers shown separately." % DAYS
    src = [{"name": "EDINET（有価証券報告書）", "org": "金融庁", "url": "https://disclosure2.edinet-fsa.go.jp/", "license": "EDINET API 利用規約に従って取得"}]
    cols = [{"key": "name", "label": "会社（有価証券報告書）", "label_en": "Company", "type": "link"}, {"key": "ind", "label": "業種", "label_en": "Industry"},
            {"key": "rate", "label": "利益に対する法人税等（当期分）", "label_en": "Current tax / pre-tax profit", "type": "num", "fmt": "pct", "bar": True},
            {"key": "paid_rate", "label": "その年に支払った税金÷利益", "label_en": "Cash tax paid / profit", "type": "num", "fmt": "pct"},
            {"key": "pre", "label": "税引前利益（億円）", "label_en": "Pre-tax profit (100M JPY)", "type": "num"},
            {"key": "cur", "label": "法人税等（億円）", "label_en": "Tax (100M JPY)", "type": "num"}, {"key": "period", "label": "決算期", "label_en": "Period"},
            {"key": "basis", "label": "基準", "label_en": "Basis"}]
    R = [{"id": "low", "tab": "税率が低い", "tab_en": "Lowest", "title": "利益に対して、その年の法人税等が少ない大企業（日本基準）", "title_en": "Big companies with the lowest current tax relative to profit",
          "desc": "法定実効税率は約30%。低い理由は会社ごとに異なり、違法を意味しません。", "rows": low, "columns": cols, "method": meth, "method_en": meth_en,
          "share_label": "name", "share_value": "rate", "trend": oc.trend(low, "ind", 50, "社", "社")},
         {"id": "paid", "tab": "実際の支払い", "tab_en": "Cash paid", "title": "その年に実際に払った税金（キャッシュ・フロー）が少ない会社", "title_en": "Lowest cash tax paid",
          "desc": "支払いの時期は決算期とずれるため、前年の利益にかかる税金を払っていることがあります。", "rows": paid, "columns": cols, "method": meth, "method_en": meth_en,
          "share_label": "name", "share_value": "paid_rate", "trend": oc.trend(paid, "ind", 50, "社", "社")},
         {"id": "high", "tab": "税率が高い", "tab_en": "Highest", "title": "利益に対する法人税等（当期分）が多い会社（日本基準）", "title_en": "Highest", "rows": list(reversed(low)),
          "columns": cols, "method": meth, "method_en": meth_en, "share_label": "name", "share_value": "rate"},
         {"id": "ifrs", "tab": "IFRSの会社", "tab_en": "IFRS filers", "title": "IFRS採用企業の税金費用（繰延税金を含む）", "title_en": "IFRS filers (tax expense incl. deferred)",
          "desc": "繰延税金を含むため、その年に払う税金とは一致しません。日本基準の会社とは直接比べられません。", "rows": ifrs_rows, "columns": cols, "method": meth, "method_en": meth_en,
          "share_label": "name", "share_value": "rate"},
         {"id": "ind", "tab": "業種別", "tab_en": "By industry", "title": "業種ごとの負担率（日本基準・利益の合計に対する税の合計）", "title_en": "By industry", "rows": irows,
          "method": meth, "method_en": meth_en, "share_label": "ind", "share_value": "rate",
          "columns": [{"key": "ind", "label": "業種", "label_en": "Industry"}, {"key": "rate", "label": "負担率", "label_en": "Rate", "type": "num", "fmt": "pct", "bar": True},
                      {"key": "n", "label": "社数", "label_en": "Companies", "type": "num"}, {"key": "pre", "label": "税引前利益の合計（億円）", "label_en": "Profit (100M JPY)", "type": "num"}]}]
    if refund:
        R.insert(3, {"id": "refund", "tab": "還付", "tab_en": "Refunds", "title": "その年の法人税等がマイナス（還付）だった会社", "title_en": "Net refunds",
                     "rows": refund, "columns": cols, "method": meth, "method_en": meth_en, "share_label": "name", "share_value": "rate"})
    meta = {"data_period": "直近%d日に提出された有価証券報告書" % DAYS,
            "headline": "税引前利益100億円以上の日本基準の%d社で、利益に対するその年の法人税等は合計%.1f%%。法定実効税率（約30%%）を下回る会社は%d社、10%%未満は%d社でした。" % (
                len(low), allr * 100, sum(1 for r in low if r["rate"] < 0.30), sum(1 for r in low if r["rate"] < 0.10)),
            "headline_en": "Across %d JGAAP companies with ≥JPY10bn profit, current tax was %.1f%% of pre-tax profit." % (len(low), allr * 100),
            "stats": [{"label": "日本基準の対象会社", "label_en": "JGAAP companies", "value": len(low), "unit": "社"},
                      {"label": "全体の負担率（当期分）", "label_en": "Overall rate", "value": allr * 100, "fmt": "1", "unit": "%"},
                      {"label": "負担率10%未満の会社", "label_en": "Below 10%", "value": sum(1 for r in low if r["rate"] < 0.10), "unit": "社"},
                      {"label": "IFRSの会社（別タブ）", "label_en": "IFRS filers", "value": len(ifrs_rows), "unit": "社"}], "sources": src}
    search = [{"n": r["name"], "s": r["ind"], "u": r["name_url"], "k": [["負担率", "%.1f%%" % (r["rate"] * 100)], ["基準", r["basis"][:6]], ["税引前利益", "%.0f億円" % r["pre"]]]} for r in rows]
    oc.write(meta, R, search=search)


if __name__ == "__main__":
    oc.main(run)
