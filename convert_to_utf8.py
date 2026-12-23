#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""将 Git 可见文本文件转换为 UTF-8；默认 dry-run，显式 --apply 才写盘。

审修状态：未审｜审者：—｜审日：—｜审层：—｜结论锚：—
件类：论述
> 状态：审中｜变更：见 §五
> 本件回答：怎样在 Git 未忽略文件面内检测编码、预检并转换为 UTF-8。
> 本件不回答：提交范围是否获准、产物质量是否合格、是否应当推送。
> 一眼答案：先跑默认 dry-run 看报告；确认待转明细后才使用 --apply。 → §五

用法:
    python convert_to_utf8.py [目录] [--apply] [--dry-run] [--report 报告.json]
                              [--backup] [--ext .py,.txt] [--strip-bom]
                              [--eol lf|crlf|none] [--workers N] [--verbose]
                              [--git | --changed | --paths-file 清单]

说明:
    - 文件枚举只认 Git：git ls-files -z --cached --others --exclude-standard。
      不自行实现 .gitignore 匹配，也不递归扫描目录；.git、node_modules 等
      被忽略目录不会进入扫描面。--changed/--paths-file 仅在该全集上筛选。
    - 默认 dry-run；只有显式 --apply 才写盘。--dry-run 保留为兼容参数。
    - 判定顺序：BOM → 严格 UTF-8 → GB18030；均失败则列为 unknown，不猜、
      不强转。内容含 NUL 字节直接计为二进制并跳过。
    - 默认只改编码，不动换行字节；--eol lf/crlf 是显式的换行统一选项。
    - 每个实际处理件记录转换前 SHA-256/体积；待转件记录预计转换后值，
      --apply 成功后记录实际转换后 SHA-256/体积。
    - 报告默认写入 <Git 根>/审计报告/utf8转换/utf8_<时间戳>_<模式>.json；
      该目录在本仓被 .gitignore 忽略。可用 --report 改到其他位置。
    - 线程数默认按文件量与 CPU 自适应；--workers 1 为串行，0 为自动。
"""

# 输出目录＝原位（本器只按原路径改写输入件；--backup 亦随原文件同目录）

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

# 并行参数：I/O 密集任务，线程数＝min(文件数, MAX_WORKERS, max(MIN_WORKERS, CPU×4))
MAX_WORKERS = 32
MIN_WORKERS = 4

TOOL_VERSION = "2.0"
GIT_LIST_ARGS = ["ls-files", "-z", "--cached", "--others", "--exclude-standard"]
BOM_UTF8 = b"\xef\xbb\xbf"
BOM_UTF16_LE = b"\xff\xfe"
BOM_UTF16_BE = b"\xfe\xff"
BOM_UTF32_LE = b"\xff\xfe\x00\x00"
BOM_UTF32_BE = b"\x00\x00\xfe\xff"

STATUS_LABELS = {
    "utf8": "已 UTF-8",
    "pending": "待转",
    "converted": "已转换",
    "binary": "二进制跳过",
    "unknown": "解不了",
    "error": "读取/写入失败",
}


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def looks_binary(data: bytes) -> bool:
    """唯一二进制内容判据：含 NUL 字节；不使用扩展名或控制字节比例猜测。"""
    return b"\x00" in data


def detect_bom(data: bytes) -> str | None:
    """只识别有明确 BOM 的 Unicode 编码；不猜无 BOM 的 UTF-16/32。"""
    if data.startswith(BOM_UTF8):
        return "utf-8-sig"
    # UTF-32 LE 的前两字节与 UTF-16 LE 相同，必须先判更长的 BOM。
    if data.startswith(BOM_UTF32_LE) or data.startswith(BOM_UTF32_BE):
        return "utf-32"
    if data.startswith(BOM_UTF16_LE) or data.startswith(BOM_UTF16_BE):
        return "utf-16"
    return None


def detect_encoding(data: bytes) -> str | None:
    """按 BOM → 严格 UTF-8 → GB18030 判定；None 表示无法可靠解码。

    调用方对无已知文本 BOM 且含 NUL 的内容应直接判二进制。返回 utf-8-sig
    表示保留/处理 UTF-8 BOM；utf-16/utf-32 只由 BOM 识别。
    """
    bom_enc = detect_bom(data)
    if bom_enc is not None:
        return bom_enc
    try:
        data.decode("utf-8")
        return "utf-8"
    except UnicodeDecodeError:
        pass
    try:
        data.decode("gb18030")
        return "gb18030"
    except UnicodeDecodeError:
        return None


def decode_text(data: bytes, enc: str) -> str:
    """按已判定编码严格解码；utf-8-sig 会去掉文本首的 BOM 字符。"""
    return data.decode(enc, errors="strict")


def detect_eol(text: str) -> tuple[str, dict[str, int]]:
    """统计换行形态；不改文本。"""
    crlf = text.count("\r\n")
    lf = text.count("\n") - crlf
    cr = text.count("\r") - crlf
    counts = {"crlf": crlf, "lf": lf, "cr": cr}
    present = [name for name, n in counts.items() if n]
    if not present:
        style = "none"
    elif len(present) > 1:
        style = "mixed"
    else:
        style = present[0]
    return style, counts


def unify_eol(text: str, eol: str) -> tuple[str, str | None]:
    """统一换行符；返回 (文本, 变更说明)。变更说明为 None 表示无需改动。

    先把 CRLF 与孤立 CR 拉平为 LF，再按目标形态落位——保证混合换行一律统一。
    """
    if eol == "lf":
        if "\r" not in text:
            return text, None
        fixed = text.replace("\r\n", "\n").replace("\r", "\n")
        return fixed, "CRLF/CR -> LF"
    if eol == "crlf":
        has_lone_lf = bool(re.search(r"(?<!\r)\n", text))
        has_lone_cr = bool(re.search(r"\r(?!\n)", text))
        if not has_lone_lf and not has_lone_cr:
            return text, None
        fixed = text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n")
        return fixed, "LF/CR -> CRLF"
    return text, None


def build_planned_output(
    data: bytes, enc: str, args: argparse.Namespace
) -> tuple[bytes | None, list[str], str, dict[str, int]]:
    """生成预计转换结果；None 表示无需改写。

    默认 eol=none 时不触碰任何 CR/LF。UTF-8 BOM 默认原样保留；只有显式
    --strip-bom 才去除。若同时显式要求统一 EOL，则保留 BOM 并只改 EOL。
    """
    had_utf8_bom = enc == "utf-8-sig"
    text = decode_text(data, enc)
    eol_style, eol_counts = detect_eol(text)
    details: list[str] = []

    if enc == "utf-8-sig":
        if args.strip_bom:
            details.append("UTF-8 BOM -> UTF-8(no BOM)")
    elif enc != "utf-8":
        details.append(f"{enc} -> UTF-8")

    if args.eol != "none":
        text, eol_detail = unify_eol(text, args.eol)
        if eol_detail:
            details.append(eol_detail)

    if not details:
        return None, details, eol_style, eol_counts

    payload = text.encode("utf-8", errors="strict")
    if had_utf8_bom and not args.strip_bom:
        payload = BOM_UTF8 + payload
    return payload, details, eol_style, eol_counts


def auto_worker_count(task_count: int) -> int:
    """按任务量与 CPU 自适应线程数：I/O 密集取 4×CPU，封顶 32、保底 4。"""
    cpu = os.cpu_count() or 4
    ideal = min(MAX_WORKERS, max(MIN_WORKERS, cpu * 4))
    return max(1, min(ideal, task_count))


def run_git(root: Path, args: list[str]) -> bytes:
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), *args], capture_output=True, check=False
        )
    except OSError as exc:
        raise RuntimeError(f"无法执行 git: {exc}") from exc
    if proc.returncode != 0:
        msg = proc.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(f"git 命令失败（{root}）: {msg}")
    return proc.stdout


def git_root(directory: Path) -> Path:
    """解析目录所属 Git 根；枚举始终在根上按固定命令执行。"""
    if not directory.is_dir():
        raise RuntimeError(f"目录不存在 -> {directory}")
    raw = run_git(directory, ["rev-parse", "--show-toplevel"])
    text = raw.decode("utf-8", "replace").strip()
    if not text:
        raise RuntimeError("git 未返回仓库根")
    root = Path(text)
    if not root.is_absolute():
        root = directory / root
    return root.resolve()


def parse_git_paths(raw: bytes) -> list[str]:
    """解析 Git -z 输出；路径统一为仓库相对的 / 分隔形式。"""
    names: list[str] = []
    for item in raw.split(b"\0"):
        if not item:
            continue
        name = os.fsdecode(item).replace("\\", "/")
        while name.startswith("./"):
            name = name[2:]
        names.append(name)
    return names


def norm_key(rel: str) -> str:
    return os.path.normcase(rel.replace("/", os.sep))


def declared_candidates(root: Path, base_dir: Path, paths_file: str) -> set[str]:
    """读取显式清单并返回仓库相对路径集合。

    清单兼容 UTF-8 文本（每行一个相对路径）与 NUL 分隔格式；绝对路径和
    爬出仓库根的路径一律拒绝。这里只做路径规范化，不绕过 Git 可见性筛选。
    """
    raw = Path(paths_file).read_bytes()
    if b"\0" in raw:
        names = [n.decode("utf-8") for n in raw.split(b"\0") if n]
    else:
        names = [
            line.strip()
            for line in raw.decode("utf-8-sig").splitlines()
            if line.strip()
        ]

    root_resolved = root.resolve()
    out: set[str] = set()
    for name in names:
        rel = name.replace("\\", "/")
        while rel.startswith("./"):
            rel = rel[2:]
        if not rel:
            continue
        if rel.startswith("/") or re.match(r"^[A-Za-z]:", rel) or ".." in rel.split("/"):
            raise RuntimeError(f"申报路径必须是仓库内相对路径: {name}")
        candidate = (base_dir / rel).resolve()
        try:
            inside = candidate.relative_to(root_resolved)
        except ValueError as exc:
            raise RuntimeError(f"申报路径越出仓库根: {name}") from exc
        out.add(inside.as_posix())
    return out


def analyze_file(root: Path, rel: str, args: argparse.Namespace) -> dict:
    """读取并检测单件；不写盘。任何异常收敛到记录，不打断整批。"""
    path = root / Path(*rel.split("/"))
    rec = {
        "path": rel,
        "status": "error",
        "encoding": "",
        "will_change": False,
        "change": "",
        "eol": "",
        "eol_counts": None,
        "before_sha256": None,
        "before_size": None,
        "planned_after_sha256": None,
        "planned_after_size": None,
        "after_sha256": None,
        "after_size": None,
        "details": "",
        "error": "",
    }
    try:
        data = path.read_bytes()
    except PermissionError as exc:
        rec["encoding"] = "locked"
        rec["error"] = f"被占用或无读取权限: {exc}"
        return rec
    except (OSError, MemoryError) as exc:
        rec["encoding"] = "read-error"
        rec["error"] = f"读取失败: {exc}"
        return rec

    rec["before_sha256"] = sha256_bytes(data)
    rec["before_size"] = len(data)

    # 用户指定的硬规则：含 NUL 直接不进转换面，不为 UTF-16/32 BOM 破例。
    if looks_binary(data):
        rec["status"] = "binary"
        rec["encoding"] = "NUL-binary"
        rec["details"] = "含 NUL 字节，未进入编码转换面"
        return rec

    enc = detect_encoding(data)
    if enc is None:
        rec["status"] = "unknown"
        rec["encoding"] = "unknown"
        rec["details"] = "BOM/严格 UTF-8/GB18030 均无法可靠解码"
        return rec

    rec["encoding"] = enc
    try:
        planned, details, eol_style, eol_counts = build_planned_output(data, enc, args)
    except (UnicodeDecodeError, UnicodeEncodeError) as exc:
        rec["status"] = "unknown"
        rec["encoding"] = f"{enc}-decode-error"
        rec["details"] = "判定后严格解码失败，未强转"
        rec["error"] = str(exc)
        return rec

    rec["eol"] = eol_style
    rec["eol_counts"] = eol_counts
    if planned is None:
        rec["status"] = "utf8"
        rec["after_sha256"] = rec["before_sha256"]
        rec["after_size"] = rec["before_size"]
        return rec

    rec["status"] = "pending"
    rec["will_change"] = True
    rec["change"] = "、".join(details)
    rec["planned_after_sha256"] = sha256_bytes(planned)
    rec["planned_after_size"] = len(planned)
    return rec


def write_report(
    path: Path,
    root: Path,
    args: argparse.Namespace,
    records: list[dict],
    summary: dict,
    phase: str,
    started_at: str,
) -> None:
    """写单个 JSON 报告；files 数组每条压缩为一行，便于大仓逐行查看。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload_meta = {
        "schema": "utf8-conversion-report/v2",
        "tool_version": TOOL_VERSION,
        "phase": phase,
        "started_at": started_at,
        "finished_at": datetime.now().isoformat(timespec="seconds"),
        "git_root": str(root),
        "mode": "apply" if args.apply else "dry-run",
        "git_enumeration": "git ls-files -z --cached --others --exclude-standard",
        "encoding_order": ["BOM", "strict-utf-8", "gb18030"],
        "binary_rule": "content contains NUL (checked before decoding)",
        "eol_policy": args.eol,
        "strip_bom": bool(args.strip_bom),
        "backup": bool(args.backup),
        "summary": summary,
    }
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write("{\n")
        fh.write('  "meta": ')
        json.dump(payload_meta, fh, ensure_ascii=False, indent=2)
        fh.write(',\n  "files": [\n')
        for idx, rec in enumerate(records):
            line = json.dumps(rec, ensure_ascii=False, separators=(",", ":"))
            fh.write("    " + line)
            if idx + 1 < len(records):
                fh.write(",")
            fh.write("\n")
        fh.write("  ]\n}\n")


def print_scan_row(rec: dict, verbose: bool) -> None:
    """dry-run 逐件只给三列：路径／检出编码／是否会改；详情进 JSON 报告。"""
    del verbose  # 保留参数位以兼容调用；--verbose 另打印 Git 扫描读数。
    change = "yes" if rec["will_change"] else "no"
    print(f"{rec['path']} | {rec['encoding'] or '-'} | will_change={change}")


def apply_pending(
    root: Path, args: argparse.Namespace, records: list[dict]
) -> tuple[int, int]:
    """逐个复核 before SHA 后写盘；返回 (成功数, 失败数)。

    写前复核防止扫描后其他进程/窗口改动被覆盖。输出按原文件字节重新生成，
    不把整批待转内容长期缓存在内存里。
    """
    written = 0
    failed = 0
    for rec in records:
        if not rec["will_change"]:
            continue
        path = root / Path(*rec["path"].split("/"))
        try:
            current = path.read_bytes()
            if sha256_bytes(current) != rec["before_sha256"]:
                raise RuntimeError("扫描后文件已变化，已跳过以防覆盖")
            enc = detect_encoding(current)
            if enc is None:
                raise RuntimeError("写前重新判定失败")
            planned, _, _, _ = build_planned_output(current, enc, args)
            if planned is None:
                raise RuntimeError("写前未生成预期转换结果")
            if sha256_bytes(planned) != rec["planned_after_sha256"]:
                raise RuntimeError("写前转换结果与预检哈希不一致")

            if args.backup:
                shutil.copy2(path, path.with_name(path.name + ".bak"))
            path.write_bytes(planned)

            after = path.read_bytes()
            actual_sha = sha256_bytes(after)
            if actual_sha != rec["planned_after_sha256"] or len(after) != len(planned):
                raise RuntimeError("写后复核哈希/体积不一致")
            rec["status"] = "converted"
            rec["after_sha256"] = actual_sha
            rec["after_size"] = len(after)
            rec["error"] = ""
            written += 1
            print(f"[已写入] {rec['path']} | {enc} -> utf-8 | sha256={actual_sha[:16]}")
        except (OSError, UnicodeError, RuntimeError) as exc:
            rec["status"] = "error"
            rec["encoding"] = rec["encoding"] or "write-error"
            rec["error"] = str(exc)
            rec["after_sha256"] = None
            rec["after_size"] = None
            failed += 1
            print(f"[写入失败] {rec['path']} | {exc}")
    return written, failed


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Git 可见文件批量转 UTF-8（默认 dry-run，--apply 才写盘）"
    )
    parser.add_argument("directory", nargs="?", default=".", help="目标目录，默认当前目录")
    parser.add_argument("--apply", action="store_true", help="实际写盘；不加则只预检")
    parser.add_argument("--dry-run", action="store_true",
                        help="兼容旧参数：只检测不写入（默认即 dry-run）")
    parser.add_argument("--report", default="",
                        help="报告 JSON 路径；默认 <Git根>/审计报告/utf8转换/ 下")
    parser.add_argument("--backup", action="store_true", help="转换前生成 <文件名>.bak 备份")
    parser.add_argument("--ext", default="", help="仅处理指定扩展名，逗号分隔，如: .py,.txt")
    parser.add_argument("--strip-bom", action="store_true", help="将带 BOM 的 UTF-8 重写为无 BOM UTF-8")
    parser.add_argument("--eol", choices=["lf", "crlf", "none"], default="none",
                        help="显式统一换行：lf / crlf / none（默认，保留原换行字节）")
    parser.add_argument("--workers", type=int, default=0,
                        help="并行线程数（0＝自适应，1＝串行）")
    parser.add_argument("--git", action="store_true",
                        help="兼容旧参数：默认即只处理 Git 可见文件")
    parser.add_argument("--changed", action="store_true",
                        help="在 Git 可见全集上再筛工作区改动文件（修改＋未跟踪新增）")
    parser.add_argument("--paths-file", default="",
                        help="在 Git 可见全集上再筛清单内路径（UTF-8 逐行或 NUL 分隔）；与 --changed 互斥")
    parser.add_argument("-v", "--verbose", action="store_true",
                        help="额外打印 Git 原始条目、待检测数与线程数；逐件三列默认均输出")
    args = parser.parse_args()

    if args.workers < 0:
        parser.error("--workers 必须 >= 0")
    if args.paths_file and args.changed:
        parser.error("--paths-file 与 --changed 互斥")
    if args.apply and args.dry_run:
        parser.error("--apply 与 --dry-run 互斥")

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")

    started_at = datetime.now().isoformat(timespec="seconds")
    try:
        directory = Path(args.directory).resolve()
        root = git_root(directory)
    except (RuntimeError, OSError) as exc:
        print(f"错误: {exc}")
        sys.exit(2)

    if directory != root:
        try:
            dir_rel = directory.relative_to(root).as_posix()
        except ValueError:
            print(f"错误: 目标目录越出 Git 根: {directory}")
            sys.exit(2)
    else:
        dir_rel = ""

    exts = None
    if args.ext:
        exts = {
            x.lower() if x.lower().startswith(".") else "." + x.lower()
            for x in (e.strip() for e in args.ext.split(","))
            if x
        }

    requested: set[str] | None = None
    requested_keys: set[str] | None = None
    if args.paths_file:
        try:
            requested = declared_candidates(root, root, args.paths_file)
            requested_keys = {norm_key(p) for p in requested}
        except (OSError, UnicodeError, RuntimeError) as exc:
            print(f"错误: 读取申报路径清单失败 -> {exc}")
            sys.exit(2)

    changed_keys: set[str] | None = None
    if args.changed:
        try:
            changed_raw = run_git(root, ["ls-files", "-z", "-m", "-o", "--exclude-standard"])
            changed_keys = {norm_key(n) for n in parse_git_paths(changed_raw)}
        except RuntimeError as exc:
            print(f"错误: {exc}")
            sys.exit(2)

    try:
        raw = run_git(root, GIT_LIST_ARGS)
        git_names = parse_git_paths(raw)
    except RuntimeError as exc:
        print(f"错误: {exc}")
        sys.exit(2)

    visible_keys = {norm_key(n): n for n in git_names}
    not_git_visible: set[str] = set()
    if requested is not None:
        not_git_visible = {p for p in requested if norm_key(p) not in visible_keys}

    selected: list[str] = []
    scope_matched = 0
    missing = 0
    nonregular = 0
    excluded_by_ext = 0
    dir_key = norm_key(dir_rel) if dir_rel else ""
    for rel in sorted(git_names, key=norm_key):
        key = norm_key(rel)
        if dir_key and not (key == dir_key or key.startswith(dir_key + os.sep)):
            continue
        if requested_keys is not None and key not in requested_keys:
            continue
        if changed_keys is not None and key not in changed_keys:
            continue
        scope_matched += 1
        path = root / Path(*rel.split("/"))
        if path.is_symlink():
            nonregular += 1
            continue
        if not path.is_file():
            # cached 中的已删除文件、gitlink 目录等；不是可读取的普通文件。
            missing += 1
            continue
        if exts is not None and path.suffix.lower() not in exts:
            excluded_by_ext += 1
            continue
        selected.append(rel)

    # 报告路径若在 Git 可见面内，排除当前即将生成的报告自身（通常它在 ignored 目录）。
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    if args.report:
        report_path = Path(args.report)
        if not report_path.is_absolute():
            report_path = Path.cwd() / report_path
        report_path = report_path.resolve()
    else:
        report_path = (
            root / "审计报告" / "utf8转换" / f"utf8_{stamp}_{'apply' if args.apply else 'dryrun'}.json"
        )
    report_key = norm_key(report_path.relative_to(root).as_posix()) if report_path.is_relative_to(root) else None
    report_self_excluded = 0
    if report_key:
        before_report_filter = len(selected)
        selected = [rel for rel in selected if norm_key(rel) != report_key]
        report_self_excluded = before_report_filter - len(selected)

    workers = args.workers if args.workers > 0 else auto_worker_count(len(selected))
    if args.verbose:
        print(f"[Git] 根={root} | 原始条目={len(git_names)} | 待检测={len(selected)} | 线程={workers}")

    records: list[dict] = []
    if workers <= 1:
        for rel in selected:
            rec = analyze_file(root, rel, args)
            records.append(rec)
            print_scan_row(rec, args.verbose)
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            # map 保序：输出与报告按路径排序，结果与串行一致。
            for rec in pool.map(lambda rel: analyze_file(root, rel, args), selected):
                records.append(rec)
                print_scan_row(rec, args.verbose)

    def count_status(status: str) -> int:
        return sum(1 for r in records if r["status"] == status)

    pending = sum(1 for r in records if r["will_change"])
    summary = {
        "total_enumerated": len(records),
        "git_paths_matched": scope_matched,
        "utf8": count_status("utf8"),
        "pending_conversion": pending,
        "unknown": count_status("unknown"),
        "binary_skipped": count_status("binary"),
        "actual_written": 0,
        "write_failed": 0,
        "read_error": count_status("error"),
        "converted_after_apply": count_status("converted"),
        "bom_utf8": sum(1 for r in records if r["encoding"] == "utf-8-sig"),
        "git_entries_raw": len(git_names),
        "missing_or_nonfile": missing + nonregular,
        "missing": missing,
        "symlink_skipped": nonregular,
        "excluded_by_ext": excluded_by_ext,
        "report_self_excluded": report_self_excluded,
        "not_git_visible_requested": len(not_git_visible),
    }

    # apply 前先把完整明细落盘；即使后续写盘失败，也有写前清单可查。
    phase = "apply-pending" if args.apply else "dry-run"
    try:
        write_report(report_path, root, args, records, summary, phase, started_at)
    except OSError as exc:
        print(f"错误: 报告写入失败，停止（apply 不会在无写前清单时继续）: {exc}")
        sys.exit(2)

    if args.apply:
        print(f"\n[APPLY] 待转总数={pending}；全部扫描/待转明细已在上方及写前报告中列全：{report_path}")
        print("[APPLY] 现在开始逐件复核写前 SHA-256 并写入；任何扫描后变化都会跳过。")
        sys.stdout.flush()
        written, failed = apply_pending(root, args, records)
        summary["actual_written"] = written
        summary["write_failed"] = failed
        summary["read_error"] = sum(
            1 for r in records if r["status"] == "error" and r["before_sha256"] is None
        )
        summary["converted_after_apply"] = written
        try:
            write_report(report_path, root, args, records, summary, "apply-finished", started_at)
        except OSError as exc:
            print(f"错误: 写后报告更新失败: {exc}")
            sys.exit(1)
    else:
        summary["actual_written"] = 0

    print("\n===== 汇总 =====")
    print(
        f"总枚举数: {summary['total_enumerated']}"
        f"（实际读取检测的 Git 普通文件；Git 匹配路径 {summary['git_paths_matched']}）"
    )
    print(f"已 UTF-8: {summary['utf8']}")
    print(f"待转: {summary['pending_conversion']}")
    print(f"解不了: {summary['unknown']}")
    print(f"二进制跳过: {summary['binary_skipped']}")
    print(f"实际写入数: {summary['actual_written']}")
    extra = []
    if summary["read_error"]:
        extra.append(f"读取失败={summary['read_error']}")
    if summary["write_failed"]:
        extra.append(f"写入失败={summary['write_failed']}")
    if summary["missing_or_nonfile"]:
        extra.append(f"缺失/非普通文件={summary['missing_or_nonfile']}")
    if summary["excluded_by_ext"]:
        extra.append(f"扩展名筛除={summary['excluded_by_ext']}")
    if summary["not_git_visible_requested"]:
        extra.append(f"申报但非 Git 可见={summary['not_git_visible_requested']}")
    if extra:
        print("其他: " + "；".join(extra))
    print(f"报告: {report_path}")
    if not args.apply:
        print("模式: dry-run（未写任何目标文件；确认后显式加 --apply 才转换）")

    if summary["write_failed"]:
        sys.exit(1)


if __name__ == "__main__":
    main()

_FACE_TAIL = """
## 收口三行

- 已定：文件枚举只走 `git ls-files -z --cached --others --exclude-standard`；默认 dry-run，`--apply` 才写；判定限 BOM／严格 UTF-8／GB18030，NUL 计二进制。
- 未闭合：本器只负责编码与显式换行选项，不判定提交范围，也不保证转换后的业务内容正确。
- 下一步：先审阅 dry-run 报告中的待转与 unknown 明细；确需写盘时由用户显式执行 `--apply`。

## 五、变更记录

| 日期 | 改了什么 |
| --- | --- |
| 2026-12-16 | T-900494：新增 `--paths-file`，与 `--changed` 互斥；上传前转码可限定在本单申报清单内，避免扫改他窗文件。 |
| 2026-12-17 | 枚举统一为 Git 可见全集；默认 dry-run＋`--apply`；判定收窄为 BOM→UTF-8→GB18030；NUL 直接计二进制；增加前后哈希、体积与 JSON 报告。 |
"""
