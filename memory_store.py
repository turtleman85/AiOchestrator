"""
🧠 장기 메모리 (Long-term Memory)
- 프로젝트별로 과거 분석 리포트를 로컬 JSON에 저장한다. (외부 전송 없음, 완전 로컬)
- 다음 분석 시 해당 프로젝트의 최근 기억 요약을 컨텍스트로 주입하여
  반복 조회를 줄이고 이전 결론을 이어가게 한다.

저장 위치: ./memory/<project>.json  (프로젝트별 파일)
각 항목: { ts, jira_key, summary, request_excerpt }
"""
import os
import json
import re
from datetime import datetime

MEMORY_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "memory")
MAX_ENTRIES_PER_PROJECT = int(os.getenv("MEMORY_MAX_ENTRIES", "20"))      # 프로젝트당 최대 보관 개수
MAX_SUMMARY_CHARS = int(os.getenv("MEMORY_SUMMARY_CHARS", "1200"))        # 항목 1건 요약 최대 길이
MAX_INJECT_ENTRIES = int(os.getenv("MEMORY_INJECT_ENTRIES", "3"))         # 프롬프트에 주입할 최근 기억 수


def _safe_name(project: str) -> str:
    """파일명으로 안전한 프로젝트 키로 변환."""
    return re.sub(r"[^A-Za-z0-9_.-]", "_", str(project))[:80] or "default"


def _path(project: str) -> str:
    return os.path.join(MEMORY_DIR, f"{_safe_name(project)}.json")


def _load(project: str) -> list:
    p = _path(project)
    if not os.path.exists(p):
        return []
    try:
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _summarize(report_text: str) -> str:
    """리포트 본문에서 핵심만 추려 요약 문자열을 만든다. (LLM 없이 규칙 기반)"""
    if not report_text:
        return ""
    text = report_text.strip()
    # 헤딩/핵심 줄(원인, 테이블, 경로 등) 우선 추출
    keep_lines = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if (s.startswith("#") or s.startswith("-") or s.startswith("*")
                or re.search(r"(원인|Root Cause|테이블|table|경로|Controller|Service|에러|Exception|결론)", s, re.IGNORECASE)):
            keep_lines.append(s)
        if sum(len(x) for x in keep_lines) > MAX_SUMMARY_CHARS:
            break
    summary = "\n".join(keep_lines) if keep_lines else text
    if len(summary) > MAX_SUMMARY_CHARS:
        summary = summary[:MAX_SUMMARY_CHARS] + " …(요약 절삭)"
    return summary


def remember(project: str, report_text: str, jira_key: str = "", request_excerpt: str = ""):
    """프로젝트 분석 결과를 장기 메모리에 저장."""
    try:
        os.makedirs(MEMORY_DIR, exist_ok=True)
        entries = _load(project)
        entries.append({
            "ts": datetime.now().isoformat(timespec="seconds"),
            "jira_key": (jira_key or "").strip(),
            "request_excerpt": (request_excerpt or "")[:200],
            "summary": _summarize(report_text),
        })
        # 최신 N개만 보관
        entries = entries[-MAX_ENTRIES_PER_PROJECT:]
        with open(_path(project), "w", encoding="utf-8") as f:
            json.dump(entries, f, ensure_ascii=False, indent=2)
        return True
    except Exception as e:
        print(f"⚠️ [Memory] 저장 실패 ({project}): {e}")
        return False


def recall(project: str, limit: int = None) -> str:
    """
    프로젝트의 최근 기억을 프롬프트 주입용 문자열로 반환. 없으면 빈 문자열.
    """
    limit = limit or MAX_INJECT_ENTRIES
    entries = _load(project)
    if not entries:
        return ""
    recent = entries[-limit:]
    blocks = []
    for e in reversed(recent):  # 최신 먼저
        head = f"- [{e.get('ts', '')}]"
        if e.get("jira_key"):
            head += f" (Jira {e['jira_key']})"
        if e.get("request_excerpt"):
            head += f" 요청: {e['request_excerpt']}"
        blocks.append(f"{head}\n{e.get('summary', '')}")
    return (f"[🧠 '{project}' 프로젝트의 과거 분석 기억 (최근 {len(recent)}건) — "
            f"이미 밝혀진 사실은 재조사하지 말고 이어서 분석하십시오]\n" + "\n\n".join(blocks))


def recall_for_projects(projects, limit_per_project: int = None) -> str:
    """여러 프로젝트의 기억을 합쳐 반환 (db_meta 등 비프로젝트 키 제외)."""
    chunks = []
    for proj in (projects or []):
        if proj in ("db_meta",):
            continue
        r = recall(proj, limit=limit_per_project)
        if r:
            chunks.append(r)
    return "\n\n".join(chunks)
