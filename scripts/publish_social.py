#!/usr/bin/env python3
"""Publish the latest CoreBrief bundle to Threads (@corebrief_kr) and X (@CoreBrief_gl).

Publishes ONLY when the required API secrets are present in environment variables;
otherwise logs clearly and exits 0 so the workflow never fails before tokens are set.

Environment variables
---------------------
Threads Graph API (KR):
    THREADS_USER_ID, THREADS_ACCESS_TOKEN, PUBLIC_IMAGE_BASE_URL
X API v2 (Global):
    X_API_KEY, X_API_SECRET, X_ACCESS_TOKEN, X_ACCESS_TOKEN_SECRET

Usage:
    python3 scripts/publish_social.py
    python3 scripts/publish_social.py --bundle output/20261222-1215-bundle.json
    python3 scripts/publish_social.py --dry-run
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
OUTPUT_DIR = BASE_DIR / "output"
PUSH_LOG = OUTPUT_DIR / "publish-log.jsonl"

THREADS_API = "https://graph.threads.net/v1.0"
THREADS_CAPTION_LIMIT = 500
X_CAPTION_LIMIT = 280
X_MEDIA_UPLOAD_URL = "https://upload.twitter.com/1.1/media/upload.json"
X_TWEET_URL = "https://api.x.com/2/tweets"


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def log(msg: str) -> None:
    print(f"[publish] {msg}", flush=True)


def append_push_log(entry: dict) -> None:
    try:
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        with PUSH_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


def resolve_bundle(arg: str | None) -> Path:
    if arg:
        p = Path(arg)
        if not p.is_absolute():
            p = BASE_DIR / p if not p.exists() else p
        if not p.exists():
            p = Path(arg)
        if not p.exists():
            raise FileNotFoundError(f"bundle not found: {arg}")
        return p
    latest = OUTPUT_DIR / "latest.json"
    if latest.exists():
        try:
            rel = json.loads(latest.read_text(encoding="utf-8")).get("bundle")
            if rel:
                p = BASE_DIR / rel
                if p.exists():
                    return p
        except Exception:  # noqa: BLE001
            pass
    bundles = sorted(OUTPUT_DIR.glob("*-bundle.json"), key=lambda p: p.stat().st_mtime)
    if not bundles:
        raise FileNotFoundError("no bundle JSON found in output/")
    return bundles[-1]


def write_bundle(bundle: dict, path: Path) -> None:
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(bundle, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


# ---------------------------------------------------------------------------
# Threads Graph API (@corebrief_kr)
# ---------------------------------------------------------------------------
def _threads_request(method: str, path: str, *, data: dict | None = None, params: dict | None = None,
                     timeout: int = 30) -> dict:
    import requests

    url = f"{THREADS_API}/{path.lstrip('/')}"
    try:
        r = requests.request(method, url, data=data, params=params, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"Threads API request error: {exc}") from exc
    if r.status_code >= 400:
        raise RuntimeError(f"Threads API HTTP {r.status_code}: {r.text[:600]}")
    try:
        return r.json()
    except Exception:  # noqa: BLE001
        return {"raw": r.text[:600]}


def publish_threads(kr: dict) -> dict:
    user_id = os.environ.get("THREADS_USER_ID", "").strip()
    token = os.environ.get("THREADS_ACCESS_TOKEN", "").strip()
    image_base = os.environ.get("PUBLIC_IMAGE_BASE_URL", "").strip().rstrip("/")

    missing = []
    if not user_id:
        missing.append("THREADS_USER_ID")
    if not token:
        missing.append("THREADS_ACCESS_TOKEN")
    if not image_base:
        repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
        if repo:
            image_base = f"https://raw.githubusercontent.com/{repo}/main"
        else:
            missing.append("PUBLIC_IMAGE_BASE_URL")
    if missing:
        return {"state": "skipped", "reason": "missing " + ", ".join(missing), "checked_at": now_iso()}

    caption = (kr.get("caption") or "").strip()
    reply_text = (kr.get("reply") or "").strip()
    if len(caption) > THREADS_CAPTION_LIMIT:
        caption = caption[: THREADS_CAPTION_LIMIT - 1] + "…"
    card_rel = (kr.get("card_image") or "").lstrip("/")
    image_url = f"{image_base}/{card_rel}"
    alt_text = (kr.get("headline", "") + " — " + " / ".join(kr.get("facts", [])))[:1000]

    # 1) Create image container
    created = _threads_request(
        "POST", f"{user_id}/threads",
        data={
            "media_type": "IMAGE",
            "image_url": image_url,
            "text": caption,
            "alt_text": alt_text,
            "access_token": token,
        },
    )
    container_id = created.get("id")
    if not container_id:
        raise RuntimeError(f"Threads container creation returned no id: {created}")

    # 2) Wait for the container to finish processing (max ~60s)
    status = None
    for _ in range(20):
        try:
            st = _threads_request("GET", container_id, params={"fields": "status,error_message", "access_token": token})
        except Exception as exc:  # noqa: BLE001
            log(f"threads container status check failed: {exc}")
            break
        status = st.get("status")
        if status == "FINISHED":
            break
        if status in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Threads container status {status}: {st.get('error_message', '')}")
        time.sleep(3)
    log(f"threads image container {container_id} status={status}")

    # 3) Publish image post
    published = _threads_request(
        "POST", f"{user_id}/threads_publish",
        data={"creation_id": container_id, "access_token": token},
    )
    post_id = published.get("id")
    if not post_id:
        raise RuntimeError(f"Threads publish returned no id: {published}")

    # 4) Reply with source + subscribe link
    reply_post_id = None
    if reply_text:
        rep = _threads_request(
            "POST", f"{user_id}/threads",
            data={
                "media_type": "TEXT",
                "text": reply_text[:THREADS_CAPTION_LIMIT],
                "reply_to_id": post_id,
                "access_token": token,
            },
        )
        rep_container = rep.get("id")
        if rep_container:
            for _ in range(10):
                try:
                    st = _threads_request("GET", rep_container, params={"fields": "status", "access_token": token})
                    if st.get("status") == "FINISHED":
                        break
                    if st.get("status") in ("ERROR", "EXPIRED"):
                        raise RuntimeError(f"Threads reply container status {st.get('status')}")
                except RuntimeError:
                    raise
                except Exception:  # noqa: BLE001
                    break
                time.sleep(2)
            rep_pub = _threads_request(
                "POST", f"{user_id}/threads_publish",
                data={"creation_id": rep_container, "access_token": token},
            )
            reply_post_id = rep_pub.get("id")

    permalink = None
    try:
        info = _threads_request("GET", post_id, params={"fields": "permalink", "access_token": token})
        permalink = info.get("permalink")
    except Exception:  # noqa: BLE001
        pass

    result = {
        "state": "published",
        "post_id": post_id,
        "reply_post_id": reply_post_id,
        "permalink": permalink,
        "image_url": image_url,
        "published_at": now_iso(),
    }
    if not permalink:
        result["permalink_note"] = "permalink 조회 실패 (게시 자체는 성공)"
    return result


# ---------------------------------------------------------------------------
# X API v2 (@CoreBrief_gl)  — OAuth 1.0a user context
# ---------------------------------------------------------------------------
def publish_x(gl: dict) -> dict:
    required = ["X_API_KEY", "X_API_SECRET", "X_ACCESS_TOKEN", "X_ACCESS_TOKEN_SECRET"]
    missing = [k for k in required if not os.environ.get(k, "").strip()]
    if missing:
        return {
            "state": "skipped",
            "reason": "missing " + ", ".join(missing),
            "note": "X API 무료 플랜은 게시 한도(월 약 500건, 변동 가능)와 앱 권한(Read and Write) 확인 필요",
            "checked_at": now_iso(),
        }
    try:
        from requests_oauthlib import OAuth1Session
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"requests-oauthlib not installed: {exc}") from exc

    oauth = OAuth1Session(
        os.environ["X_API_KEY"].strip(),
        client_secret=os.environ["X_API_SECRET"].strip(),
        resource_owner_key=os.environ["X_ACCESS_TOKEN"].strip(),
        resource_owner_secret=os.environ["X_ACCESS_TOKEN_SECRET"].strip(),
    )

    caption = (gl.get("caption") or "").strip()
    reply_text = (gl.get("reply") or "").strip()
    if len(caption) > X_CAPTION_LIMIT:
        caption = caption[: X_CAPTION_LIMIT - 1] + "…"

    img_path = BASE_DIR / (gl.get("card_image") or "")
    if not img_path.exists():
        raise RuntimeError(f"card image not found: {img_path}")

    # 1) Upload media (v1.1 media upload endpoint, OAuth 1.0a)
    with img_path.open("rb") as f:
        files = {"media": (img_path.name, f, "image/png")}
        r = oauth.post(X_MEDIA_UPLOAD_URL, files=files, data={"media_category": "tweet_image"}, timeout=60)
    if r.status_code >= 400:
        raise RuntimeError(f"X media upload HTTP {r.status_code}: {r.text[:500]}")
    media_id = str(r.json().get("media_id_string") or r.json().get("media_id") or "")
    if not media_id:
        raise RuntimeError(f"X media upload returned no media id: {r.text[:300]}")

    # 2) Post tweet with image
    r = oauth.post(X_TWEET_URL, json={"text": caption, "media": {"media_ids": [media_id]}}, timeout=30)
    if r.status_code >= 400:
        raise RuntimeError(f"X tweet HTTP {r.status_code}: {r.text[:500]}")
    tweet_id = str(r.json().get("data", {}).get("id") or "")
    if not tweet_id:
        raise RuntimeError(f"X tweet returned no id: {r.text[:300]}")

    # 3) Reply with source + subscribe link
    reply_tweet_id = None
    if reply_text:
        r2 = oauth.post(
            X_TWEET_URL,
            json={"text": reply_text, "reply": {"in_reply_to_tweet_id": tweet_id}},
            timeout=30,
        )
        if r2.status_code >= 400:
            raise RuntimeError(
                f"X reply failed after tweet {tweet_id} was posted — HTTP {r2.status_code}: {r2.text[:400]}"
            )
        reply_tweet_id = str(r2.json().get("data", {}).get("id") or "") or None

    return {
        "state": "published",
        "tweet_id": tweet_id,
        "reply_tweet_id": reply_tweet_id,
        "url": f"https://x.com/i/web/status/{tweet_id}",
        "media_id": media_id,
        "published_at": now_iso(),
    }


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main() -> int:
    ap = argparse.ArgumentParser(description="Publish CoreBrief bundle to Threads and X")
    ap.add_argument("--bundle", help="bundle JSON path (default: output/latest.json → bundle)")
    ap.add_argument("--dry-run", action="store_true", help="print payloads without calling APIs")
    ap.add_argument("--strict", action="store_true", help="exit 1 if any platform publish errors")
    args = ap.parse_args()

    try:
        bundle_path = resolve_bundle(args.bundle)
    except FileNotFoundError as exc:
        log(f"no bundle to publish ({exc}) — skipping")
        return 0

    bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
    run_id = bundle.get("run_id") or bundle_path.name
    log(f"bundle={bundle_path.relative_to(BASE_DIR) if bundle_path.is_relative_to(BASE_DIR) else bundle_path} run_id={run_id}")

    if bundle.get("dry_run"):
        log("bundle is marked dry_run=true — nothing to publish")
        return 0

    if args.dry_run:
        for key, platform in (("kr", "threads"), ("gl", "x")):
            sec = bundle.get(key)
            if not sec:
                log(f"{platform}: section '{key}' not in bundle — skip")
                continue
            log(f"{platform} DRY-RUN — image={sec.get('card_image')} caption_chars={len(sec.get('caption',''))}")
            print("----- caption -----")
            print(sec.get("caption"))
            print("----- reply -----")
            print(sec.get("reply"))
            print("-------------------")
        return 0

    errors = 0
    results: dict[str, dict] = {}

    # ---- Threads (KR) ----
    kr = bundle.get("kr")
    if kr:
        cur = (kr.get("publish") or {}).get("threads") or {}
        if cur.get("state") == "published":
            log(f"threads (@corebrief_kr): already published (post_id={cur.get('post_id')}) — skip")
            results["threads"] = cur
        else:
            try:
                res = publish_threads(kr)
            except Exception as exc:  # noqa: BLE001
                errors += 1
                res = {"state": "error", "error": str(exc), "failed_at": now_iso()}
            kr.setdefault("publish", {})["threads"] = res
            results["threads"] = res
            log(f"threads (@corebrief_kr): {res.get('state')}"
                + (f" — {res.get('reason') or res.get('error') or res.get('permalink') or ''}"))
    else:
        log("threads (@corebrief_kr): bundle has no 'kr' section — skip")

    # ---- X (GL) ----
    gl = bundle.get("gl")
    if gl:
        cur = (gl.get("publish") or {}).get("x") or {}
        if cur.get("state") == "published":
            log(f"x (@CoreBrief_gl): already published (tweet_id={cur.get('tweet_id')}) — skip")
            results["x"] = cur
        else:
            try:
                res = publish_x(gl)
            except Exception as exc:  # noqa: BLE001
                errors += 1
                res = {"state": "error", "error": str(exc), "failed_at": now_iso()}
            gl.setdefault("publish", {})["x"] = res
            results["x"] = res
            log(f"x (@CoreBrief_gl): {res.get('state')}"
                + (f" — {res.get('reason') or res.get('error') or res.get('url') or ''}"))
    else:
        log("x (@CoreBrief_gl): bundle has no 'gl' section — skip")

    bundle["publish_checked_at"] = now_iso()
    write_bundle(bundle, bundle_path)
    append_push_log({"run_id": run_id, "checked_at": bundle["publish_checked_at"], "results": results})

    if args.strict and errors:
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
