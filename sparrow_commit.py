"""
🛡️ 스패로우 검사 + 안전한 로컬 커밋

개발 에이전트가 코드를 수정한 뒤:
  1) 현재 브랜치 확인 (보호 브랜치 금지, 지라 키가 있으면 브랜치 이름에 그 키가 들어 있어야 함)
  2) 에이전트가 바꾼 파일만 골라냄 (개발 시작 전 저장소 상태와 비교 → 사용자의 기존 작업은 제외)
  3) 스패로우(sparrow-cli) 수시 분석 → 완료 확인 → 결과 해석
  4) 분석이 끝났을 때만 해당 파일만 로컬 커밋 (push 는 하지 않음)

별도 기능: check_branch_with_sparrow()
  개발과 무관하게, 선택한 프로젝트의 '브랜치 변경분'(기준 브랜치 대비 커밋된 변경 + 작업 중 변경)을 수시 분석만 요청한다.

설정은 sparrow-vuln-check 스킬과 같은 위치/키를 쓴다. (비밀번호 값은 읽지 않고 파일 경로만 CLI 에 넘긴다)
  - 사용자 공통  : ~/.sparrow/config.json   (cli, server, user, passwordFile)
  - 프로젝트별   : <프로젝트>/.sparrow/config.json   (projectKey, profile, extensions)
"""
import os
import re
import csv
import io
import json
import time
import shutil
import subprocess
from datetime import datetime

PROTECTED_BRANCHES = {"master", "main", "develop", "dev", "development", "staging", "prod", "production"}
PROTECTED_PREFIXES = ("release/", "hotfix/")
DEFAULT_EXTENSIONS = ["java", "jsp", "xml", "js", "properties"]

SPARROW_TIMEOUT_SEC = int(os.getenv("SPARROW_TIMEOUT_SEC", "900"))      # 분석 완료 대기 상한
SPARROW_POLL_SEC = int(os.getenv("SPARROW_POLL_SEC", "10"))             # 상태 확인 간격
BLOCK_ON_FINDINGS = os.getenv("SPARROW_BLOCK_ON_FINDINGS", "false").strip().lower() == "true"  # 이슈가 있으면 커밋 보류

MAX_BASELINE_FILES = 2000     # 개발 전 변경 파일이 이보다 많으면 범위를 가를 수 없어 자동 커밋 포기
MAX_COMMIT_FILES = 100        # 에이전트 변경이 이보다 많으면 이상 징후로 보고 자동 커밋 보류
MAX_CHECK_FILES = int(os.getenv("SPARROW_MAX_CHECK_FILES", "300"))   # 수시분석 1회 대상 파일 상한

# 브랜치 변경분 계산의 기준 후보. 저장소마다 origin/HEAD 가 production, aws_master 등으로 제각각이라 믿지 않고,
# 후보 중 현재 브랜치와 '가장 가까운(앞선 커밋 수가 가장 적은)' 것을 고른다.
CHECK_BASE_CANDIDATES = ["origin/development", "development", "origin/master", "master", "origin/main", "main"]


# ───────────────────────── git 보조 ─────────────────────────
def _git(path, *args, input_bytes=None, timeout=120):
    return subprocess.run(["git", *args], cwd=path, input=input_bytes, capture_output=True, timeout=timeout)


def _txt(b):
    if not b:
        return ""
    for enc in ("utf-8", "cp949"):
        try:
            return b.decode(enc)
        except UnicodeDecodeError:
            continue
    return b.decode("utf-8", errors="replace")


def _tail(s, n=300):
    s = (s or "").strip()
    return s if len(s) <= n else "…" + s[-n:]


def _excluded(rel_path):
    """커밋 대상에서 제외할 경로 (도구 산출물/로그/리포트)."""
    p = rel_path.replace("\\", "/")
    parts = p.split("/")
    if ".sparrow" in parts or "report" in parts[:1] or ".idea" in parts or "node_modules" in parts:
        return True
    name = parts[-1]
    return name.endswith(".log") or name.startswith("hs_err_pid")


def _status_entries(path):
    """git status 를 {경로: XY} 로 읽는다 (-z 로 한글/공백 경로 안전)."""
    p = _git(path, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    if p.returncode != 0:
        raise RuntimeError(f"git status 실패: {_tail(_txt(p.stderr))}")
    parts = p.stdout.split(b"\0")
    entries, i = {}, 0
    while i < len(parts):
        e = parts[i]
        if not e:
            i += 1
            continue
        xy = e[:2].decode("ascii", "replace")
        name = e[3:].decode("utf-8", "replace")
        if xy[0] in "RC":          # 이름 변경/복사는 다음 토큰이 원본 경로
            i += 1
        entries[name] = xy
        i += 1
    return entries


def _hash_files(path, names):
    """작업 트리 파일의 내용 해시. 없는 파일(삭제)은 'DELETED'."""
    hashes, existing = {}, []
    for n in names:
        if os.path.isfile(os.path.join(path, n)):
            existing.append(n)
        else:
            hashes[n] = "DELETED"
    if existing:
        p = _git(path, "hash-object", "--stdin-paths", input_bytes=("\n".join(existing) + "\n").encode("utf-8"))
        outs = _txt(p.stdout).split()
        if p.returncode != 0 or len(outs) != len(existing):
            raise RuntimeError(f"git hash-object 실패: {_tail(_txt(p.stderr))}")
        hashes.update(dict(zip(existing, outs)))
    return hashes


def snapshot_repo(path):
    """개발 시작 전 저장소 상태 기록. (사용자가 이미 작업 중이던 변경을 구분하기 위함)"""
    entries = _status_entries(path)
    head = _txt(_git(path, "rev-parse", "HEAD").stdout).strip()
    if len(entries) > MAX_BASELINE_FILES:
        return {"overflow": True, "files": {}, "head": head}
    hashes = _hash_files(path, list(entries))
    return {"overflow": False, "head": head,
            "files": {n: {"xy": xy, "hash": hashes[n]} for n, xy in entries.items()}}


def agent_changes(path, baseline):
    """기준선 이후 에이전트가 바꾼 파일을 나눈다.
    반환: (touched=커밋 대상, mixed=사용자 변경과 섞여 제외, deleted=삭제된 파일)"""
    now = snapshot_repo(path)
    touched, mixed, deleted = [], [], []
    for name, cur in now["files"].items():
        if _excluded(name):
            continue
        base = baseline["files"].get(name)
        if base is None:                       # 개발 전엔 깨끗했던 파일
            (deleted if cur["hash"] == "DELETED" else touched).append(name)
        elif base["hash"] != cur["hash"]:      # 사용자가 이미 고치던 파일을 에이전트가 또 수정
            mixed.append(name)
    return sorted(touched), sorted(mixed), sorted(deleted), now


def _branch_has_jira_key(branch, jira_key):
    """브랜치 이름에 지라 키가 '온전한 토큰'으로 들어 있는지 확인.
    feature/GRIT-297664, feature/GRIT-297664-ars-grm, GRIT-297664-ars 는 통과, feature/GRIT-2976640 이나 GRIT-29766 은 불통."""
    key = jira_key.split("/")[-1]
    return re.search(rf"(?<![0-9A-Za-z]){re.escape(key)}(?![0-9])", branch) is not None


def check_branch(path, jira_key):
    """커밋해도 되는 브랜치인지 확인. 반환: (ok, 브랜치명, 사유)"""
    p = _git(path, "rev-parse", "--abbrev-ref", "HEAD")
    branch = _txt(p.stdout).strip()
    if p.returncode != 0 or branch in ("", "HEAD"):
        return False, branch or "(알 수 없음)", "브랜치를 확인할 수 없습니다 (커밋 없음 또는 detached HEAD)."
    low = branch.lower()
    if low in PROTECTED_BRANCHES or low.startswith(PROTECTED_PREFIXES):
        return False, branch, f"보호 브랜치 '{branch}' 에는 자동 커밋하지 않습니다. '브랜치 생성' 옵션을 켜거나 작업 브랜치로 전환하세요."
    if jira_key and not _branch_has_jira_key(branch, jira_key):
        key = jira_key.split("/")[-1]
        return False, branch, f"현재 브랜치 '{branch}' 에 지라 키 '{key}' 가 없습니다. (예: feature/{key}, feature/{key}-설명)"
    return True, branch, ""


# ───────────────────────── 스패로우 ─────────────────────────
def _detect_cli():
    for name in ("sparrow-cli.cmd", "sparrow-cli"):
        w = shutil.which(name)
        if w:
            return w
    local = os.environ.get("LOCALAPPDATA", "")
    cand = os.path.join(local, "Programs", "Sparrow Enterprise GUI Client", "sparrow-cli.cmd")
    return cand if os.path.isfile(cand) else ""


def load_sparrow_config(project_path, home=None):
    """사용자 공통 → 프로젝트별 순으로 덮어써 읽는다. 반환: (cfg, 부족한 항목 목록)"""
    home = home or os.path.expanduser("~")
    cfg = {}
    for p in (os.path.join(home, ".sparrow", "config.json"), os.path.join(project_path, ".sparrow", "config.json")):
        if os.path.isfile(p):
            try:
                with open(p, "r", encoding="utf-8-sig") as f:
                    cfg.update({k: v for k, v in json.load(f).items() if not k.startswith("_")})
            except Exception as e:
                raise ValueError(f"{p} 를 읽을 수 없습니다: {e}")
    cfg.setdefault("extensions", DEFAULT_EXTENSIONS)
    if not cfg.get("cli"):
        cfg["cli"] = _detect_cli()
    if cfg.get("passwordFile"):
        cfg["passwordFile"] = os.path.expanduser(cfg["passwordFile"])
    missing = [k for k in ("server", "user", "passwordFile", "projectKey", "profile") if not cfg.get(k)]
    if not cfg.get("cli") or not os.path.isfile(cfg["cli"]):
        missing.append("cli(sparrow-cli 실행 파일)")
    if cfg.get("passwordFile") and not os.path.isfile(cfg["passwordFile"]):
        missing.append("passwordFile(비밀번호 파일이 없음)")
    return cfg, missing


def _run_cli(cfg, args, timeout):
    cmd = [cfg["cli"], *args, "-s", cfg["server"], "-u", cfg["user"], "-p", cfg["passwordFile"]]
    p = subprocess.run(cmd, capture_output=True, timeout=timeout)
    return p.returncode, _txt(p.stdout), _txt(p.stderr)


def _find_status_in_json(text, analysis_id):
    dec = json.JSONDecoder()
    for m in re.finditer(r"[\[{]", text):
        try:
            obj, _ = dec.raw_decode(text[m.start():])
        except ValueError:
            continue
        stack = [obj]
        while stack:
            cur = stack.pop()
            if isinstance(cur, dict):
                if str(cur.get("id")) == str(analysis_id):
                    for k in ("status", "state", "analysisStatus"):
                        if cur.get(k):
                            return str(cur[k]).strip().lower()
                stack.extend(cur.values())
            elif isinstance(cur, list):
                stack.extend(cur)
        return None
    return None


def _analysis_status(cfg, analysis_id):
    """list analysis 출력에서 해당 분석의 상태를 찾는다. 실제 서버는 텍스트 표로 응답하며, JSON 형식도 함께 지원한다."""
    code, out, err = _run_cli(cfg, ["list", "analysis", "-k", cfg["projectKey"]], 120)
    text = out + "\n" + err
    st = _find_status_in_json(text, analysis_id)
    if st:
        return st
    m = re.search(rf"\b{re.escape(str(analysis_id))}\b", text)
    if m:
        w = re.search(r"(completed|failed|stopped|cancel\w*|error|running|waiting|pending|queued|progress\w*)",
                      text[m.start(): m.start() + 400], re.I)
        if w:
            return w.group(1).lower()
    return None


def _parse_result_csv(path):
    raw = open(path, "rb").read()
    text = None
    for enc in ("utf-8-sig", "cp949"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    rows = list(csv.DictReader(io.StringIO(text or raw.decode("utf-8", "replace"))))
    out = []
    for r in rows:
        r = {(k or "").strip(): (v or "").strip() for k, v in r.items()}
        def num(k):
            try:
                return int(float(r.get(k) or 0))
            except ValueError:
                return 0
        out.append({"file": r.get("file", ""), "issues": num("issueCount"),
                    "risks": [num(f"risk{i}") for i in range(1, 6)], "status": r.get("status", ""),
                    "analysisId": r.get("analysisId", "")})
    return out


def run_sparrow(project_path, files, cfg, progress=print):
    """스패로우 수시(ADHOC) 분석. 반환 dict: ok, analysis_id, issues, flagged(파일별), message"""
    exts = {e.lower().lstrip(".") for e in cfg.get("extensions", DEFAULT_EXTENSIONS)}
    targets = [os.path.join(project_path, f) for f in files if os.path.splitext(f)[1].lower().lstrip(".") in exts]
    targets = [t for t in targets if os.path.isfile(t)]
    if not targets:
        return {"ok": True, "skipped": True, "message": "스패로우 대상 확장자 파일이 없어 분석을 생략했습니다."}

    sdir = os.path.join(project_path, ".sparrow")
    os.makedirs(sdir, exist_ok=True)
    try:   # 팀 저장소의 .gitignore 는 건드리지 않고 로컬 exclude 에만 등록
        exc = os.path.join(project_path, ".git", "info", "exclude")
        if os.path.isdir(os.path.dirname(exc)):
            cur = open(exc, encoding="utf-8").read() if os.path.isfile(exc) else ""
            if ".sparrow/" not in cur:
                open(exc, "a", encoding="utf-8").write(("\n" if cur and not cur.endswith("\n") else "") + ".sparrow/\n")
    except Exception:
        pass

    # 분석 대상 파일은 위에서 확장자로 이미 걸렀다. 요청의 extensions 는 Sparrow 플러그인이 보내는 값("*")과 맞춘다.
    spec = {"type": "adhoc", "profile": cfg["profile"],
            "targets": [{"type": "file", "path": targets, "extensions": ["*"], "basePath": project_path}]}
    aj = os.path.join(sdir, "analysis.json")
    with open(aj, "w", encoding="utf-8", newline="\n") as f:      # BOM 없는 UTF-8 (한글 프로필명 보호)
        json.dump(spec, f, ensure_ascii=False)

    progress(f"🛡 [Sparrow] 분석 요청: {len(targets)}개 파일 (프로젝트 키 {cfg['projectKey']})")
    code, out, err = _run_cli(cfg, ["create", "analysis", "-k", cfg["projectKey"], "-f", aj], 300)
    m = re.search(r'"id"\s*:\s*"?(\d+)', out + err)
    if not m:
        ec = re.search(r"-6\d\d", out + err)
        return {"ok": False, "message": f"분석 요청 실패{' (오류 ' + ec.group(0) + ')' if ec else ''}: {_tail(out + chr(10) + err)}"}
    aid = m.group(1)

    deadline = time.time() + SPARROW_TIMEOUT_SEC
    csv_path = os.path.join(sdir, f"result-{aid}.csv")
    status = None
    while time.time() < deadline:
        time.sleep(SPARROW_POLL_SEC)
        status = _analysis_status(cfg, aid)
        if status and re.search(r"fail|stop|cancel|error", status):
            return {"ok": False, "analysis_id": aid, "message": f"분석 ID {aid} 가 '{status}' 상태로 끝났습니다. 서버 화면에서 확인하세요."}
        if status is None or "complete" in status:        # 상태를 못 읽는 경우에도 결과 수신을 시도
            c2, o2, e2 = _run_cli(cfg, ["get", "analysis", "-i", aid, "--out", csv_path], 300)
            if os.path.isfile(csv_path) and os.path.getsize(csv_path) > 0:
                rows = _parse_result_csv(csv_path)
                if rows and all(re.search(r"complete", r["status"], re.I) or not r["status"] for r in rows):
                    flagged = [r for r in rows if r["issues"] > 0]
                    return {"ok": True, "analysis_id": aid, "issues": sum(r["issues"] for r in rows),
                            "files": len(rows), "flagged": flagged, "csv": csv_path,
                            "message": f"분석 완료 (ID {aid})"}
    return {"ok": False, "analysis_id": aid, "message": f"분석 ID {aid} 가 {SPARROW_TIMEOUT_SEC}초 안에 끝나지 않았습니다. (마지막 상태: {status or '확인 불가'})"}


# ───────────────────────── 커밋 ─────────────────────────
def _jira_title(jira_info):
    m = re.search(r"티켓명:\s*(.+)", jira_info or "")
    return m.group(1).strip() if m else ""


def build_commit_message(jira_key, jira_info, model_label, files, sparrow):
    title = _jira_title(jira_info) or "AI 오케스트레이터 자동 개발 결과"
    # 저장소의 기존 커밋 형식("GRIT-297664 : 설명")에 맞춘다
    head = f"{jira_key.split('/')[-1]} : {title}" if jira_key else title
    if len(head) > 72:
        head = head[:71] + "…"
    lines = [head, "", f"AI 오케스트레이터 자동 개발 결과 (개발 모델: {model_label})", f"- 변경 파일 {len(files)}개"]
    if sparrow.get("skipped"):
        lines.append("- Sparrow: 대상 확장자 파일 없음 (분석 생략)")
    else:
        lines.append(f"- Sparrow: 분석 ID {sparrow.get('analysis_id')}, 이슈 {sparrow.get('issues', 0)}건")
    return "\n".join(lines) + "\n"


def commit_files(path, files, message):
    for i in range(0, len(files), 40):
        p = _git(path, "add", "--", *files[i:i + 40])
        if p.returncode != 0:
            return False, f"git add 실패: {_tail(_txt(p.stderr))}"
    # --only: 사용자가 미리 stage 해 둔 다른 파일은 이번 커밋에 포함하지 않는다
    p = _git(path, "commit", "--only", "-F", "-", "--", *files, input_bytes=message.encode("utf-8"))
    if p.returncode != 0:
        return False, f"git commit 실패: {_tail(_txt(p.stdout) + _txt(p.stderr))}"
    return True, _txt(_git(path, "rev-parse", "--short", "HEAD").stdout).strip()


def scan_and_commit(project_path, project_name, baseline, jira_key, jira_info, model_label, build_state="skipped",
                    progress=print, home=None):
    """개발 직후 호출. 결과를 마크다운 문자열로 돌려준다. (커밋은 모든 확인을 통과했을 때만)"""
    def result(lines):
        return f"[{project_name}] 스패로우 검사 + 커밋\n" + "\n".join(f"- {l}" for l in lines)

    try:
        if baseline is None or baseline.get("overflow"):
            return result(["개발 전 변경 파일이 너무 많아 에이전트 변경분을 구분할 수 없어 커밋하지 않았습니다."])
        if build_state == "failed":
            return result(["빌드 검증을 통과하지 못해 커밋하지 않았습니다."])

        touched, mixed, deleted, now = agent_changes(project_path, baseline)
        notes = []
        if now["head"] != baseline["head"]:
            return result(["개발 도중 HEAD 가 바뀌었습니다(에이전트가 직접 커밋했을 수 있음). 자동 커밋을 건너뜁니다."])
        if mixed:
            notes.append(f"사용자 작업 중이던 파일을 에이전트가 다시 수정해 커밋에서 제외: {', '.join(mixed[:5])}{' 외' if len(mixed) > 5 else ''}")
        if deleted:
            return result([f"에이전트가 파일 {len(deleted)}개를 삭제했습니다({', '.join(deleted[:3])}…). 삭제가 포함된 변경은 자동 커밋하지 않습니다. 직접 확인 후 커밋하세요."] + notes)
        if not touched:
            return result(["에이전트가 변경한 파일이 없어 커밋할 내용이 없습니다."] + notes)
        if len(touched) > MAX_COMMIT_FILES:
            return result([f"변경 파일이 {len(touched)}개로 너무 많아 자동 커밋을 보류합니다."] + notes)

        ok, branch, why = check_branch(project_path, jira_key)
        if not ok:
            return result([f"브랜치 확인 실패: {why}", f"변경 파일 {len(touched)}개는 작업 트리에 그대로 남겨 두었습니다."] + notes)

        cfg, missing = load_sparrow_config(project_path, home=home)
        if missing:
            return result([f"스패로우 설정이 부족해 검사/커밋을 하지 않았습니다. 부족한 항목: {', '.join(missing)}",
                           "설정: ~/.sparrow/config.json 과 <프로젝트>/.sparrow/config.json (스킬 '스패로우 분석 설정해줘' 로 생성)",
                           f"브랜치 '{branch}' 의 변경 파일 {len(touched)}개는 작업 트리에 그대로 남겨 두었습니다."] + notes)

        sp = run_sparrow(project_path, touched, cfg, progress=progress)
        if not sp.get("ok"):
            return result([f"스패로우 검사 실패: {sp['message']}", "검사가 끝나지 않아 커밋하지 않았습니다."] + notes)

        lines = [f"브랜치: {branch}", f"에이전트 변경 파일 {len(touched)}개"]
        if sp.get("skipped"):
            lines.append(sp["message"])
        else:
            lines.append(f"Sparrow 분석 ID {sp['analysis_id']}: 파일 {sp['files']}개, 이슈 {sp['issues']}건")
            for r in sp["flagged"][:10]:
                lines.append(f"  · {r['file']}: {r['issues']}건 (위험도별 {r['risks']})")
            if sp["issues"] > 0 and BLOCK_ON_FINDINGS:
                return result(lines + ["SPARROW_BLOCK_ON_FINDINGS=true 설정으로 이슈가 있어 커밋하지 않았습니다."] + notes)
            if sp["issues"] > 0:
                lines.append("⚠ 이슈가 있습니다. push 전에 서버 화면에서 상세 확인(오탐 여부 포함)이 필요합니다.")

        msg = build_commit_message(jira_key, jira_info, model_label, touched, sp)
        ok, info = commit_files(project_path, touched, msg)
        if not ok:
            return result(lines + [info] + notes)
        lines.append(f"✅ 로컬 커밋 완료: {info} (push 는 하지 않았습니다)")
        return result(lines + notes)
    except Exception as e:
        return result([f"스패로우 검사/커밋 중 오류로 중단했습니다: {e}"])


# ───────────────────────── 수시분석만 따로 요청 ─────────────────────────
def _ref_exists(path, ref):
    return _git(path, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}").returncode == 0


def detect_base(path, branch):
    """현재 HEAD 와 가장 가까운(앞선 커밋이 가장 적은) 기준 브랜치를 고른다. 반환: (ref, 앞선 커밋 수) 또는 None.
    동률이면 CHECK_BASE_CANDIDATES 순서가 우선."""
    best = None
    for cand in CHECK_BASE_CANDIDATES:
        if cand == branch or cand == f"origin/{branch}" or not _ref_exists(path, cand):
            continue
        p = _git(path, "rev-list", "--count", f"{cand}..HEAD")
        if p.returncode != 0:
            continue
        n = int(_txt(p.stdout).strip() or 0)
        if best is None or n < best[1]:
            best = (cand, n)
    return best


def branch_changed_files(path, base_ref):
    """반환: (committed=기준 브랜치 대비 커밋된 변경(삭제 제외), working=아직 커밋 안 한 변경(삭제 제외))"""
    committed = []
    if base_ref:
        p = _git(path, "diff", "--name-only", "--diff-filter=ACMR", "-z", f"{base_ref}...HEAD")
        if p.returncode == 0:
            committed = [x for x in p.stdout.decode("utf-8", "replace").split("\0") if x]
    working = [n for n, xy in _status_entries(path).items() if "D" not in xy]
    committed = sorted(f for f in set(committed) if not _excluded(f))
    working = sorted(f for f in (set(working) - set(committed)) if not _excluded(f))
    return committed, working


def check_branch_with_sparrow(project_path, project_name, jira_key=None, branch=None, progress=print, home=None):
    """개발과 무관하게, 지정한 브랜치의 변경분을 스패로우 수시분석으로 요청한다. 결과를 마크다운 문자열로 반환."""
    title = f"### [{project_name}] 스패로우 수시분석" + (f" — {jira_key}" if jira_key else "")

    def out(lines):
        return title + "\n\n" + "\n".join(f"- {l}" for l in lines)

    try:
        p = _git(project_path, "rev-parse", "--abbrev-ref", "HEAD")
        current = _txt(p.stdout).strip()
        if p.returncode != 0 or current in ("", "HEAD"):
            return out(["브랜치를 확인할 수 없습니다 (커밋이 없거나 detached HEAD)."])
        notes = []
        if branch and branch != current:
            return out([f"현재 체크아웃된 브랜치는 '{current}' 입니다. 요청한 브랜치 '{branch}' 로 전환한 뒤 다시 요청하세요.",
                        "작업 중인 변경이 섞일 수 있어 브랜치를 자동으로 바꾸지 않습니다."])
        if jira_key and not _branch_has_jira_key(current, jira_key):
            notes.append(f"⚠ 브랜치 '{current}' 에 지라 키 '{jira_key.split('/')[-1]}' 가 들어 있지 않습니다. 입력을 확인하세요. (검사는 계속 진행)")

        cfg, missing = load_sparrow_config(project_path, home=home)
        if missing:
            return out([f"스패로우 설정이 부족합니다. 부족한 항목: {', '.join(missing)}",
                        "설정: ~/.sparrow/config.json 과 <프로젝트>/.sparrow/config.json"] + notes)

        base = detect_base(project_path, current)
        committed, working = branch_changed_files(project_path, base[0] if base else None)
        exts = {e.lower().lstrip(".") for e in cfg.get("extensions", DEFAULT_EXTENSIONS)}
        keep = lambda fs: [f for f in fs if os.path.splitext(f)[1].lower().lstrip(".") in exts and os.path.isfile(os.path.join(project_path, f))]
        c_files, w_files = keep(committed), keep(working)
        files = c_files + w_files

        head = [f"브랜치: {current}",
                f"기준 브랜치: {base[0]} (이 브랜치가 {base[1]}커밋 앞섬)" if base else "기준 브랜치를 찾지 못해 작업 중인 변경만 대상으로 합니다.",
                f"대상 파일 {len(files)}개 (커밋된 변경 {len(c_files)}개 + 작업 중 변경 {len(w_files)}개, 확장자 {', '.join(sorted(exts))})"]
        if not files:
            return out(head + ["스패로우로 분석할 파일이 없습니다."] + notes)
        if len(files) > MAX_CHECK_FILES:
            return out(head + [f"대상 파일이 상한({MAX_CHECK_FILES}개)을 넘어 요청하지 않았습니다. 기준 브랜치 판정이 맞는지 확인하세요."] + notes)

        sp = run_sparrow(project_path, files, cfg, progress=progress)
        if not sp.get("ok"):
            return out(head + [f"스패로우 검사 실패: {sp['message']}"] + notes)
        lines = head + [f"분석 완료: 분석 ID {sp['analysis_id']}, 파일 {sp['files']}개, 이슈 {sp['issues']}건"]
        for r in sp["flagged"][:15]:
            lines.append(f"  · {r['file']}: {r['issues']}건 (위험도별 {r['risks']})")
        lines.append("⚠ 이슈가 있습니다. 서버 화면에서 상세(오탐 여부 포함)를 확인한 뒤 push 하세요." if sp["issues"] > 0
                     else "이슈 없음. push 전 스패로우 분석 요건을 충족했습니다.")
        return out(lines + notes)
    except Exception as e:
        return out([f"스패로우 검사 중 오류로 중단했습니다: {e}"])
