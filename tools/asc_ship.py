#!/usr/bin/env python3
"""App Store の更新申請を、パスワードなしで APIキーだけで行う共通ツール（全アプリ共通）。

Codemagic のワークフロー asc-ship から実行する。中身は store/release.json に書く:
{
  "version": "1.0.2",                       # 出したいバージョン（ビルドのバージョンと同じ）
  "whats_new": {"ja": "…", "en-US": "…"},   # 更新内容（他の言語は en-US を使う）
  "review_note": "…",                      # 審査担当へのメモ（英語）
  "previews": {"ja": "store/previews/ja/preview.mp4"},  # 任意: プレイ動画
  "submit": true                            # false なら準備だけして提出しない
}
やること: バージョン作成 → 更新内容 → 動画（任意）→ ビルドの処理完了を待つ → ビルドを付ける
          → 審査メモ → 古い未提出の申請を片付け → 審査に提出
環境変数: ASC_APP_ID（なければ BUNDLE_ID から探す）、RELEASE_FILE（既定 store/release.json）
"""
import os, sys, time, json, hashlib, re
import jwt, requests

API = "https://api.appstoreconnect.apple.com/v1"

def env(*ks):
    for k in ks:
        v = os.environ.get(k)
        if v:
            return v
    sys.exit("missing env: " + "/".join(ks))

def load_key(raw):
    if raw.startswith("@file:"):
        raw = open(os.path.expanduser(raw[6:])).read().strip()
    elif os.path.isfile(os.path.expanduser(raw)):
        raw = open(os.path.expanduser(raw)).read().strip()
    raw = raw.replace("\\n", "\n")
    if "BEGIN" not in raw:
        raw = "-----BEGIN PRIVATE KEY-----\n" + raw + "\n-----END PRIVATE KEY-----"
    m = re.search(r"-----BEGIN ([A-Z ]+)-----(.*?)-----END \1-----", raw, re.S)
    if m:
        body = re.sub(r"\s+", "", m.group(2))
        raw = f"-----BEGIN {m.group(1)}-----\n" + "\n".join(body[i:i+64] for i in range(0, len(body), 64)) + f"\n-----END {m.group(1)}-----\n"
    return raw

ISSUER = env("APP_STORE_CONNECT_ISSUER_ID")
KEY_ID = env("APP_STORE_CONNECT_KEY_IDENTIFIER")
PKEY = load_key(env("APP_STORE_CONNECT_PRIVATE_KEY"))

def token():
    now = int(time.time())
    return jwt.encode({"iss": ISSUER, "iat": now, "exp": now + 1100, "aud": "appstoreconnect-v1"},
                      PKEY, algorithm="ES256", headers={"kid": KEY_ID, "typ": "JWT"})

S = requests.Session()
def call(method, url, **kw):
    if not url.startswith("http"):
        url = API + url
    r = S.request(method, url, headers={"Authorization": "Bearer " + token(), "Content-Type": "application/json"}, **kw)
    if r.status_code >= 300:
        print(method, url, r.status_code, r.text[:1500])
        r.raise_for_status()
    return r.json() if r.text else {}

REL = json.load(open(os.environ.get("RELEASE_FILE") or "store/release.json", encoding="utf-8"))
VERSION = REL["version"]
WHATS_NEW = REL.get("whats_new") or {}
NOTE = REL.get("review_note") or "Bug fixes and improvements. No sign-in is required."
PREVIEWS = REL.get("previews") or {}
SUBMIT = bool(REL.get("submit", True)) and os.environ.get("SUBMIT", "1") != "0"

# --- アプリ ---
APP_ID = os.environ.get("ASC_APP_ID", "").strip()
if not APP_ID:
    bid = env("BUNDLE_ID")
    APP_ID = call("GET", "/apps", params={"filter[bundleId]": bid})["data"][0]["id"]
print("app", APP_ID, "version", VERSION, "submit", SUBMIT)

# --- バージョン（なければ作る。未提出の別番号があれば番号を書き換える）---
EDITABLE = ("PREPARE_FOR_SUBMISSION", "DEVELOPER_REJECTED", "REJECTED", "METADATA_REJECTED", "INVALID_BINARY")
vs = call("GET", f"/apps/{APP_ID}/appStoreVersions", params={"filter[platform]": "IOS", "limit": 50})["data"]
v = next((x for x in vs if x["attributes"]["versionString"] == VERSION), None)
if v is None:
    ed = next((x for x in vs if x["attributes"]["appStoreState"] in EDITABLE), None)
    if ed:
        v = call("PATCH", f"/appStoreVersions/{ed['id']}", json={"data": {"type": "appStoreVersions", "id": ed["id"], "attributes": {"versionString": VERSION}}})["data"]
        print("renamed editable version", ed["attributes"]["versionString"], "->", VERSION)
    else:
        v = call("POST", "/appStoreVersions", json={"data": {"type": "appStoreVersions",
              "attributes": {"platform": "IOS", "versionString": VERSION},
              "relationships": {"app": {"data": {"type": "apps", "id": APP_ID}}}}})["data"]
        print("created version", VERSION)
print("version", v["id"], v["attributes"]["appStoreState"])

# --- 古い未完了の申請を片付ける ---
for s in call("GET", "/reviewSubmissions", params={"filter[app]": APP_ID, "filter[platform]": "IOS", "limit": 20})["data"]:
    st = s["attributes"]["state"]
    if st in ("UNRESOLVED_ISSUES", "READY_FOR_REVIEW") or (SUBMIT and st == "WAITING_FOR_REVIEW"):
        try:
            call("PATCH", f"/reviewSubmissions/{s['id']}", json={"data": {"type": "reviewSubmissions", "id": s["id"], "attributes": {"canceled": True}}})
            print("canceled old submission", s["id"], st)
        except Exception as e:
            print("cancel failed", s["id"], e)
for _ in range(30):
    st = call("GET", f"/appStoreVersions/{v['id']}")["data"]["attributes"]["appStoreState"]
    if st in EDITABLE:
        break
    print("waiting version state", st); time.sleep(10)

# --- 更新内容 ---
locs = call("GET", f"/appStoreVersions/{v['id']}/appStoreVersionLocalizations")["data"]
for loc in locs:
    lc = loc["attributes"]["locale"]
    wn = WHATS_NEW.get(lc) or WHATS_NEW.get(lc.split("-")[0]) or WHATS_NEW.get("en-US")
    if not wn:
        continue
    try:
        call("PATCH", f"/appStoreVersionLocalizations/{loc['id']}", json={"data": {"type": "appStoreVersionLocalizations", "id": loc["id"], "attributes": {"whatsNew": wn}}})
        print("whatsNew set", lc)
    except Exception as e:
        print("whatsNew failed", lc, e)

# --- プレイ動画（任意）---
def upload_preview(lid, path):
    sets = call("GET", f"/appStoreVersionLocalizations/{lid}/appPreviewSets")["data"]
    st = next((s for s in sets if s["attributes"]["previewType"] == "IPHONE_67"), None)
    if st:
        for pv in call("GET", f"/appPreviewSets/{st['id']}/appPreviews")["data"]:
            call("DELETE", f"/appPreviews/{pv['id']}")
    else:
        st = call("POST", "/appPreviewSets", json={"data": {"type": "appPreviewSets", "attributes": {"previewType": "IPHONE_67"},
              "relationships": {"appStoreVersionLocalization": {"data": {"type": "appStoreVersionLocalizations", "id": lid}}}}})["data"]
    b = open(path, "rb").read()
    pv = call("POST", "/appPreviews", json={"data": {"type": "appPreviews",
          "attributes": {"fileName": os.path.basename(path), "fileSize": len(b), "mimeType": "video/mp4", "previewFrameTimeCode": "00:00:03:00"},
          "relationships": {"appPreviewSet": {"data": {"type": "appPreviewSets", "id": st["id"]}}}}})["data"]
    for op in pv["attributes"]["uploadOperations"]:
        S.request(op["method"], op["url"], headers={h["name"]: h["value"] for h in op["requestHeaders"]},
                  data=b[op["offset"]:op["offset"] + op["length"]]).raise_for_status()
    call("PATCH", f"/appPreviews/{pv['id']}", json={"data": {"type": "appPreviews", "id": pv["id"],
          "attributes": {"uploaded": True, "sourceFileChecksum": hashlib.md5(b).hexdigest()}}})
    print("  uploaded preview", path)
    for _ in range(40):
        st2 = call("GET", f"/appPreviews/{pv['id']}")["data"]["attributes"].get("assetDeliveryState") or {}
        print("  preview state", st2.get("state"), st2.get("errors"))
        if st2.get("state") in ("COMPLETE", "FAILED"):
            break
        time.sleep(30)
locmap = {l["attributes"]["locale"]: l["id"] for l in locs}
for lc, path in PREVIEWS.items():
    if lc in locmap and os.path.isfile(path):
        upload_preview(locmap[lc], path)

# --- ビルド（処理が終わるまで最大30分待つ）---
b = None
for i in range(60):
    pre = call("GET", "/preReleaseVersions", params={"filter[app]": APP_ID, "filter[version]": VERSION, "filter[platform]": "IOS"})["data"]
    if pre:
        bl = call("GET", "/builds", params={"filter[preReleaseVersion]": pre[0]["id"], "filter[processingState]": "VALID", "limit": 50})["data"]
        if bl:
            b = max(bl, key=lambda x: int(x["attributes"]["version"]))
            break
    print("waiting for a processed build of", VERSION); time.sleep(30)
if not b:
    sys.exit(f"no processed build for {VERSION} yet — run ios-appstore first (APP_VERSION={VERSION})")
print("use build", b["attributes"]["version"])
if b["attributes"].get("usesNonExemptEncryption") is None:
    try:
        call("PATCH", f"/builds/{b['id']}", json={"data": {"type": "builds", "id": b["id"], "attributes": {"usesNonExemptEncryption": False}}})
        print("export compliance set (no encryption)")
    except Exception as e:
        print("export compliance skip", e)
call("PATCH", f"/appStoreVersions/{v['id']}/relationships/build", json={"data": {"type": "builds", "id": b["id"]}})
print("build attached")

# --- 審査メモ（連絡先は前のバージョンから引き継ぐ）---
rd = call("GET", f"/appStoreVersions/{v['id']}/appStoreReviewDetail").get("data")
if rd:
    call("PATCH", f"/appStoreReviewDetails/{rd['id']}", json={"data": {"type": "appStoreReviewDetails", "id": rd["id"], "attributes": {"notes": NOTE}}})
else:
    attrs = {"notes": NOTE, "demoAccountRequired": False}
    for ov in vs:
        if ov["id"] == v["id"]:
            continue
        prd = call("GET", f"/appStoreVersions/{ov['id']}/appStoreReviewDetail").get("data")
        if prd:
            for k in ("contactFirstName", "contactLastName", "contactPhone", "contactEmail"):
                if prd["attributes"].get(k):
                    attrs[k] = prd["attributes"][k]
            break
    call("POST", "/appStoreReviewDetails", json={"data": {"type": "appStoreReviewDetails", "attributes": attrs,
          "relationships": {"appStoreVersion": {"data": {"type": "appStoreVersions", "id": v["id"]}}}}})
print("review notes set")

if not SUBMIT:
    print("READY (not submitted: submit=false)"); sys.exit(0)

sub = call("POST", "/reviewSubmissions", json={"data": {"type": "reviewSubmissions", "attributes": {"platform": "IOS"},
      "relationships": {"app": {"data": {"type": "apps", "id": APP_ID}}}}})["data"]
call("POST", "/reviewSubmissionItems", json={"data": {"type": "reviewSubmissionItems",
      "relationships": {"reviewSubmission": {"data": {"type": "reviewSubmissions", "id": sub["id"]}},
                        "appStoreVersion": {"data": {"type": "appStoreVersions", "id": v["id"]}}}}})
call("PATCH", f"/reviewSubmissions/{sub['id']}", json={"data": {"type": "reviewSubmissions", "id": sub["id"], "attributes": {"submitted": True}}})
print("SUBMITTED", VERSION, call("GET", f"/reviewSubmissions/{sub['id']}")["data"]["attributes"]["state"])
