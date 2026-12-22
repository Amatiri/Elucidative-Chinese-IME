import os
import tempfile
from typing import NamedTuple
from config import DATA_FILE
from manager.dictionary import load_dictionary
from manager.file_processor import process_file
import re
from pypinyin import pinyin, Style

# 待录入表：与码表同目录，供录毕回写（纯汉字连写，无换行）
PENDING_FILE = os.path.join(os.path.dirname(DATA_FILE), "待录入.txt")
# 待录入拼音表：批量录入 "txt" 的音码来源，也是录毕回写的权威音码依据；
# 补齐/排序/格式化仍由 agent_workspace/sync_pending_pinyin.py 负责。
PENDING_PINYIN_FILE = os.path.join(os.path.dirname(DATA_FILE), "待录入_拼音.txt")
# 辅表音码格式，与 load_pending_entries() 的校验口径一致
_AUX_CODE_RE = re.compile(r"[a-z][a-z;][0-9]")
BATCH_SIZE = 10


def ensure_pending_files():
    """确保两张待录入表存在；仅补建缺失文件，不改写已有内容。"""
    for path in (PENDING_FILE, PENDING_PINYIN_FILE):
        if os.path.exists(path):
            continue
        try:
            with open(path, "x", encoding="utf-8", newline=""):
                pass
        except FileExistsError:
            # 检查后若另一进程已补建，同样保留其内容。
            continue
        except OSError as exc:
            raise OSError(f"无法创建待录入表 {path}：{exc}") from exc
        print(f"已创建空待录入表：{path}")


class PendingTableStatus(NamedTuple):
    """待录入主辅表的只读检查结果。"""
    pending_entries: list
    full_dict: dict
    main_chars: list
    aux_chars: list
    aux_only: list
    main_only: list
    aux_exists: bool
    warnings: list


final_dict = {
    "q": ["iu"], "w": ["ia", "ua"], "e": ["e"], "r": ["uan", "er"],
    "t": ["ve", "ue"], "y": ["uai", "v"], "u": ["u"], "i": ["i"],
    "o": ["o", "uo"], "p": ["un", "vn"], "a": ["a"], "s": ["ong", "iong"],
    "d": ["iang", "uang"], "f": ["en"], "g": ["eng"], "h": ["ang"],
    "j": ["an"], "k": ["ao"], "l": ["ai"], "z": ["ei"], "x": ["ie"],
    "c": ["iao"], "v": ["ui"], "b": ["ou"], "n": ["in"], "m": ["ian"],
    ";": ["ing"]
}

special_cases = {
    "hng": "hn",
    "hm": "hm",
    "ng": "nv",
    "m": "mv",
    "n": "on"
}


def get_initial(pinyin_str):
    pinyin_clean = re.sub(r'\d', '', pinyin_str)
    if not pinyin_clean:
        return 'o'
    if pinyin_clean[0] in 'jqxyw':
        return pinyin_clean[0]
    if pinyin_clean.startswith('ch'):
        return 'i'
    if pinyin_clean.startswith('sh'):
        return 'u'
    if pinyin_clean.startswith('zh'):
        return 'v'
    if pinyin_clean[0] in 'aeiou':
        return 'o'
    if pinyin_clean[0] in 'bpmfdtnlgkhzcsr':
        return pinyin_clean[0]
    return 'o'


def get_final(pinyin_str):
    pinyin_str = pinyin_str.replace('\u00fc', 'v')
    pinyin_clean = re.sub(r'\d', '', pinyin_str)
    initial = get_initial(pinyin_str)
    if initial in 'jqxyw':
        pinyin_clean = pinyin_clean.replace('v', 'u')
    if initial == 'o':
        remaining = pinyin_clean
    elif initial in 'jqxyw':
        remaining = pinyin_clean[1:] if len(pinyin_clean) > 1 else ""
    else:
        if pinyin_clean.startswith('ch'):
            remaining = pinyin_clean[2:] if len(pinyin_clean) > 2 else ""
        elif pinyin_clean.startswith('sh'):
            remaining = pinyin_clean[2:] if len(pinyin_clean) > 2 else ""
        elif pinyin_clean.startswith('zh'):
            remaining = pinyin_clean[2:] if len(pinyin_clean) > 2 else ""
        else:
            remaining = pinyin_clean[1:] if len(pinyin_clean) > 1 else ""

    if not remaining and initial == 'o':
        remaining = 'a'

    matched_final = ""
    result = ""
    final_items = sorted(final_dict.items(), key=lambda x: max(len(p) for p in x[1]), reverse=True)
    for final_code, patterns in final_items:
        for pattern in patterns:
            if remaining == pattern or remaining.startswith(pattern):
                if len(pattern) > len(matched_final):
                    matched_final, result = pattern, final_code

    return result if matched_final else ""


def get_tone(pinyin_str):
    tone_match = re.search(r'\d', pinyin_str)
    if tone_match:
        tone_num = int(tone_match.group())
        return '0' if tone_num == 5 else str(tone_num)
    return '0'


def pinyin_to_abc(pinyin_str):
    """单个读音 → 三字母音码；转换失败返回空串。

    pinyin_str 为带数字调的拼音（如 ya4）；无数字时按轻声（调 0）处理。
    """
    base = re.sub(r'\d', '', pinyin_str)
    if not base:
        return ""

    if base in special_cases:
        mapped = special_cases[base]   # 例如 "nv"
        a_code = mapped[0]
        b_code = mapped[1]
    else:
        a_code = get_initial(pinyin_str)
        b_code = get_final(pinyin_str)
    c_code = get_tone(pinyin_str)

    if a_code and b_code and c_code:
        return f"{a_code}{b_code}{c_code}"
    return ""


def hanzi_to_abc(hanzi):
    pinyin_list = pinyin(hanzi, style=Style.TONE3, heteronym=True)
    abc_codes = []

    for pinyin_variants in pinyin_list:
        for py in pinyin_variants:
            if not py:
                continue

            py_with_tone = py
            if py.endswith('5'):
                py_with_tone = py[:-1] + '0'

            # 去掉声调数字，得到纯拼音，例如 ng4 -> ng
            abc_code = pinyin_to_abc(py_with_tone)
            if abc_code and abc_code not in abc_codes:
                abc_codes.append(abc_code)

    return abc_codes if abc_codes else []


def generate_pending_list(hanzi_string, interactive=True):
    """生成待录入列表，拼音转换失败时提示手动输入音码。

    interactive=False（CLI 只查不录路径）时不弹 input()，直接采用 bb0 兜底。
    """
    existing_dict, full_dict = load_dictionary()
    pending_list = []
    for hanzi in hanzi_string:
        abc_codes = hanzi_to_abc(hanzi)
        if not abc_codes:
            if interactive:
                manual_code = input(f"{hanzi} 音码转换失败，请手动输入，回车则bb0: ").strip()
                if manual_code:
                    if len(manual_code) == 3 and not manual_code[0].isdigit() and not manual_code[1].isdigit() and manual_code[2].isdigit():
                        abc_codes = [manual_code]
                    else:
                        print(f"{manual_code}格式错误，使用bb0")
                        abc_codes = ['bb0']
                else:
                    abc_codes = ['bb0']
            else:
                abc_codes = ['bb0']
        missing_codes = []
        all_exist = True
        for abc_code in abc_codes:
            if (hanzi, abc_code) not in existing_dict:
                missing_codes.append(abc_code)
                all_exist = False
        if all_exist:
            pending_list.append((hanzi, ''))
        else:
            for abc_code in missing_codes:
                pending_list.append((hanzi, abc_code))
    return pending_list, len(pending_list), full_dict


def batch_abc_zone_lines(pending_list, full_dict):
    """按 batch_add_entries 展示段格式生成同音区显示行（只查不录，不写文件）。

    镜像自 batch_add_entries 的 425-451 行（同音区展示）与 489-491 行
    （已编码完毕），改动需同步。空音码（该字全部读音均已录入）按交互式
    输出标题 + 「字 已编码完毕」。full_dict 来自 load_dictionary()，含补码字。
    """
    hanzi_abc_map = {}
    for hanzi, abc_code in pending_list:
        if not abc_code:
            continue
        if hanzi not in hanzi_abc_map:
            hanzi_abc_map[hanzi] = []
        if abc_code not in hanzi_abc_map[hanzi]:
            hanzi_abc_map[hanzi].append(abc_code)

    lines = []
    for hanzi, abc_code in pending_list:
        if not abc_code:
            lines.append(f"========{hanzi}========")
            lines.append(f"{hanzi} 已编码完毕")
            continue
        current = hanzi_abc_map[hanzi]
        index = current.index(abc_code)
        if abc_code == current[0]:
            lines.append(f"========{hanzi}========")
        position = f"{index + 1}/{len(current)}"
        entries = full_dict.get(abc_code, [])
        if entries:
            # 已有同音字：其完整编码前 3 位即为音码，无需额外输出音码
            lines.append(f"{position}存在")
            for entry_hanzi, entry_code in entries:
                lines.append(f"***{entry_hanzi} {entry_code}***")
        else:
            # 无同音字：无可借读的音码，补输出音码以保留「查」的作用
            lines.append(f"{position}暂无 {abc_code}")
    return lines


def inspect_pending_tables():
    """只读检查主辅表：待录条目、主表/辅表各自独有的字及格式告警。

    pending_entries 为全部尚未写入码表的辅表条目（不受 BATCH_SIZE 截断），
    供下限提示和 --batch-abc 共用；本函数不读写任何文件。
    """
    existing_dict, full_dict = load_dictionary()

    main_chars = []
    if os.path.exists(PENDING_FILE):
        main_chars = list(dict.fromkeys(extract_chinese(_read_text(PENDING_FILE))))

    aux_entries = []
    warnings = []
    aux_exists = os.path.exists(PENDING_PINYIN_FILE)
    if aux_exists:
        with open(PENDING_PINYIN_FILE, encoding='utf-8-sig') as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                parts = re.split(r'[\t ]+', line, maxsplit=1)
                if len(parts) != 2 or not _AUX_CODE_RE.fullmatch(parts[1].strip()):
                    warnings.append(f"跳过格式异常行(应为「汉字 空格 音码」)：{line}")
                    continue
                aux_entries.append((parts[0].strip(), parts[1].strip()))

    aux_chars = list(dict.fromkeys(hanzi for hanzi, _ in aux_entries))
    main_set, aux_set = set(main_chars), set(aux_chars)
    aux_only = [hanzi for hanzi in aux_chars if hanzi not in main_set]
    main_only = [hanzi for hanzi in main_chars if hanzi not in aux_set]
    pending_entries = [
        entry for entry in aux_entries if entry not in existing_dict
    ]
    return PendingTableStatus(
        pending_entries=pending_entries,
        full_dict=full_dict,
        main_chars=main_chars,
        aux_chars=aux_chars,
        aux_only=aux_only,
        main_only=main_only,
        aux_exists=aux_exists,
        warnings=warnings,
    )


def pending_mismatch_lines(status):
    """生成主辅表不一致的提示行；两表一致时返回空列表。"""
    if not status.aux_only and not status.main_only:
        return []
    lines = ["待录入主表与辅表不一致："]
    if status.aux_only:
        lines.append(
            f"  辅表有、主表没有的字（{len(status.aux_only)}）：{''.join(status.aux_only)}"
        )
    if status.main_only:
        lines.append(
            f"  主表有、辅表没有的字（{len(status.main_only)}）：{''.join(status.main_only)}"
        )
    return lines


def load_pending_entries():
    """从 待录入_拼音.txt 读取「汉字 音码」条目，音码严格采用表中给出的值。

    与 generate_pending_list 的区别：不再用 pypinyin 生成音码；
    已录入码表的条目直接跳过，取前 BATCH_SIZE 条。
    返回 (待录入列表, 条目数, 完整词典)；条目数仍为本次实际加载的条数。
    两张待录入表缺失时先自动创建空文件。
    """
    ensure_pending_files()
    status = inspect_pending_tables()
    for message in status.warnings:
        print(message)
    if not status.aux_exists:
        print(f"待录入拼音表不存在：{PENDING_PINYIN_FILE}")
        return [], 0, status.full_dict
    pending_list = status.pending_entries[:BATCH_SIZE]
    return pending_list, len(pending_list), status.full_dict


def _run_pending_sync():
    """在函数内懒加载并写回同步脚本，避免 batch_entry 与 sync 顶层循环导入。"""
    try:
        from agent_workspace import sync_pending_pinyin
    except Exception as exc:
        print(f"无法导入 sync_pending_pinyin.py：{exc}")
        return False
    try:
        sync_pending_pinyin.sync(write=True)
    except SystemExit as exc:
        print(f"\n同步未完成（sync_pending_pinyin.py 退出码 {exc.code}），请检查上方提示。")
        return False
    except Exception as exc:
        print(f"运行 sync_pending_pinyin.py 失败：{exc}")
        return False
    return True


def _ask_run_pending_sync():
    """询问是否代运行同步；返回是否已成功同步。"""
    try:
        answer = input(
            "是否由程序代运行 sync_pending_pinyin.py 并写回辅表？(y/n): "
        ).strip().lower()
    except (EOFError, KeyboardInterrupt):
        print("\n未运行同步。")
        return False
    if answer not in ("y", "yes"):
        print("未运行同步。请先运行一遍 sync_pending_pinyin.py 再录入。")
        return False
    if _run_pending_sync():
        print("同步完成，未执行录入；请重新输入 txt 开始录入。")
        return True
    print("同步失败，未执行录入；请检查上方提示并手动运行 sync_pending_pinyin.py。")
    return False


def _prompt_add_pending_chars():
    """条目为 0 时，一次性读取汉字并追加到主表；不执行录入。"""
    try:
        raw = input("待录入拼音表为空或均已录入，可批量补录汉字: ")
    except (EOFError, KeyboardInterrupt):
        print("\n未补充汉字。")
        return False

    chars = list(dict.fromkeys(extract_chinese(raw)))
    if not chars:
        print("未检测到汉字，未写入 待录入.txt。")
        return False

    try:
        existing_text = _read_text(PENDING_FILE) if os.path.exists(PENDING_FILE) else ""
    except OSError as exc:
        print(f"读取 待录入.txt 失败：{exc}")
        return False
    existing_chars = list(dict.fromkeys(extract_chinese(existing_text)))
    existing_set = set(existing_chars)
    new_chars = [hanzi for hanzi in chars if hanzi not in existing_set]
    if not new_chars:
        print("输入的字均已在 待录入.txt 中，未重复写入。")
        return False

    try:
        _atomic_write_text(PENDING_FILE, "".join(existing_chars + new_chars))
    except OSError as exc:
        print(f"写入 待录入.txt 失败：{exc}")
        return False
    preview = "".join(new_chars[:30]) + ("…" if len(new_chars) > 30 else "")
    print(f"已写入 待录入.txt（新增 {len(new_chars)} 字：{preview}），未执行录入。")
    return True


def prepare_pending_txt_entry():
    """准备 txt 批量录入：检查条目下限与主辅表一致性。

    返回 (本次待录列表, 条数, 完整词典)；需要先补字或同步时返回 None，
    调用方回到输入提示，不执行录入。
    两张待录入表缺失时先自动创建空文件。
    """
    ensure_pending_files()
    status = inspect_pending_tables()
    for message in status.warnings:
        print(message)

    if not status.aux_exists:
        print(f"待录入拼音表不存在：{PENDING_PINYIN_FILE}")
        print("请先准备待录入_拼音.txt 并运行一遍 sync_pending_pinyin.py 再录入。")
        return None

    mismatch = pending_mismatch_lines(status)
    if mismatch:
        for line in mismatch:
            print(line)
        print("需先运行一遍 sync_pending_pinyin.py 同步两表后再录入。")
        _ask_run_pending_sync()
        return None

    total = len(status.pending_entries)
    if total == 0:
        if _prompt_add_pending_chars():
            print("需先运行一遍 sync_pending_pinyin.py 生成/对齐待录入_拼音.txt 后再录入。")
            _ask_run_pending_sync()
        return None

    if total < BATCH_SIZE:
        print(f"提示：待录入拼音表可录入条目仅 {total} 条，少于 {BATCH_SIZE} 条；"
              "本次将按现有条目录入。")
        print("如需补足，请先在 待录入.txt 追加汉字并运行一遍 sync_pending_pinyin.py。")

    pending_list = status.pending_entries[:BATCH_SIZE]
    return pending_list, len(pending_list), status.full_dict


def handle_conflict(han_zi, abc_code, check_list, full_code, modified_entries):
    """重码递归处理"""
    conflict_found = False
    conflict_hanzi = ""
    conflict_full_code = ""
    for entry in check_list:
        if entry[1] == full_code and entry[0] != han_zi:
            conflict_found = True
            conflict_hanzi = entry[0]
            conflict_full_code = entry[1]
            break
    if not conflict_found:
        return full_code, modified_entries
    print(f"{han_zi}与{conflict_hanzi}重码")
    new_conflict_full_code = abc_code + input(f"{conflict_hanzi}{abc_code} 形码改: ")
    new_check_list = [entry for entry in check_list if not (entry[0] == conflict_hanzi and entry[1] == conflict_full_code)]
    new_conflict_in_list = any(entry[1] == new_conflict_full_code for entry in new_check_list)
    if new_conflict_in_list:
        new_conflict_full_code, modified_entries = handle_conflict(
            conflict_hanzi, abc_code, new_check_list, new_conflict_full_code, modified_entries
        )
    modified_entries.append((conflict_hanzi, new_conflict_full_code))
    new_full_code = abc_code + input(f"{han_zi}{abc_code} 形码改: ")
    final_check_list = [entry for entry in new_check_list]
    final_check_list.append((conflict_hanzi, new_conflict_full_code))
    new_in_list = any(entry[1] == new_full_code for entry in final_check_list)
    if new_in_list:
        new_full_code, modified_entries = handle_conflict(
            han_zi, abc_code, final_check_list, new_full_code, modified_entries
        )
    abc_to_entries = {}
    for entry in modified_entries:
        key = (entry[0], entry[1][:3])
        abc_to_entries[key] = entry
    cleaned_modified_entries = list(abc_to_entries.values())
    return new_full_code, cleaned_modified_entries


def extract_chinese(text):
    """过滤出 CJK 汉字（范围与批量录入一致），保持原序"""
    return ''.join(
        ch for ch in text
        if '\u3400' <= ch <= '\u9fff' or 0x20000 <= ord(ch) <= 0x33479 or '\uf900' <= ch <= '\ufad9'
    )


def _read_text(path):
    """二进制读取 + utf-8-sig 解码；不做换行转换，保留原始 CRLF。"""
    with open(path, "rb") as f:
        return f.read().decode("utf-8-sig")


def _read_aux_lines(path):
    """辅表 → 含行尾符的原始行列表；保留原文本以便过滤后原样写回。"""
    return _read_text(path).splitlines(keepends=True)


def _atomic_write_text(path, text):
    """同目录临时文件 + os.replace 原子写；utf-8 无 BOM，换行按字面写入。"""
    directory = os.path.dirname(path) or "."
    fd, tmp_path = tempfile.mkstemp(
        dir=directory, prefix="." + os.path.basename(path) + ".", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        os.replace(tmp_path, path)
    except BaseException:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


def compute_pending_sync(main_chars, aux_lines, existing):
    """纯计算：以辅表音码为权威判定已录入条目，产出两张表的写回内容。

    main_chars : 主表去重后的汉字列表（保持顺序）
    aux_lines  : 辅表原始行列表（含行尾符）
    existing   : (汉字, 音码) 集合，来自 load_dictionary()
    返回 (新主表文本, 新辅表行列表, 主表删字列表, 辅表删条目列表, 告警列表)

    音码来源：辅表中该字列出的全部音码即权威，不再调用 pypinyin；辅表查不到
    该字时才用 hanzi_to_abc 兜底，且兜底音码只用于判定、不补写辅表。
    """
    warnings = []
    aux_by_char = {}
    parsed = []                 # [(原始行文本, (汉字, 音码) 或 None)]
    for lineno, raw_line in enumerate(aux_lines, 1):
        stripped = raw_line.strip()
        if not stripped:
            parsed.append((raw_line, None))
            continue
        parts = re.split(r"[\t ]+", stripped, maxsplit=1)
        if len(parts) == 2 and _AUX_CODE_RE.fullmatch(parts[1].strip()):
            hanzi, code = parts[0].strip(), parts[1].strip()
            parsed.append((raw_line, (hanzi, code)))
            aux_by_char.setdefault(hanzi, []).append(code)
        else:
            warnings.append(f"第 {lineno} 行格式异常（应为「汉字 空格 音码」），已保留：{stripped}")
            parsed.append((raw_line, None))

    keep_chars, removed_chars = [], []
    for ch in main_chars:
        codes = aux_by_char.get(ch)
        if not codes:
            codes = hanzi_to_abc(ch)
            if not codes:
                warnings.append(f"{ch} 辅表无条目且 pypinyin 无音码，保守保留")
                keep_chars.append(ch)
                continue
            warnings.append(f"{ch} 辅表无音码条目，暂用 pypinyin 判定：{' '.join(codes)}")
        if all((ch, code) in existing for code in codes):
            removed_chars.append(ch)
        else:
            keep_chars.append(ch)

    new_aux_lines, removed_entries = [], []
    for raw_line, entry in parsed:
        if entry and entry in existing:
            removed_entries.append(entry)
            continue
        new_aux_lines.append(raw_line)

    return "".join(keep_chars), new_aux_lines, removed_chars, removed_entries, warnings


def _sync_pending_file_legacy(existing):
    """原回写逻辑：pypinyin 全读音判定、仅写主表（from_table=False 时的回退）。"""
    with open(PENDING_FILE, encoding='utf-8-sig') as f:
        chars = extract_chinese(f.read())
    keep, removed, seen = [], [], set()
    for ch in chars:
        if ch in seen:
            continue
        seen.add(ch)
        abcs = hanzi_to_abc(ch)
        if abcs and all((ch, a) in existing for a in abcs):
            removed.append(ch)
        else:
            keep.append(ch)
    if not removed:
        print("待录入表无需回写")
        return
    ans = input(f"以下 {len(removed)} 字已全录：{''.join(removed)}，从待录入表移除？(y/n): ").strip().lower()
    if ans == 'y':
        with open(PENDING_FILE, 'w', encoding='utf-8', newline='') as f:
            f.write(''.join(keep))
        print(f"已移除，剩余 {len(keep)} 字")
    else:
        print("未移除")


def sync_pending_file(from_table=False):
    """录毕回写：移除待录入表中已录入的字与条目。

    from_table=True（批量录入输入 txt 时）：音码以 待录入_拼音.txt 为权威，
    一次确认后同时删减主表（按字）与辅表（按行），不受 pypinyin 多余异读影响。
    from_table=False：保留原先基于 pypinyin 全读音的判定（防御性回退）。
    两张待录入表缺失时先自动创建空文件。
    """
    ensure_pending_files()
    existing, _ = load_dictionary()
    if not from_table:
        _sync_pending_file_legacy(existing)
        return
    if not os.path.exists(PENDING_PINYIN_FILE):
        print(f"待录入拼音表不存在：{PENDING_PINYIN_FILE}")
        return

    main_chars = list(dict.fromkeys(extract_chinese(_read_text(PENDING_FILE))))
    aux_lines = _read_aux_lines(PENDING_PINYIN_FILE)
    new_main, new_aux, removed_chars, removed_entries, warnings = compute_pending_sync(
        main_chars, aux_lines, existing
    )
    for msg in warnings:
        print(f"[告警] {msg}")
    if not removed_chars and not removed_entries:
        print("待录入表无需回写")
        return
    print(f"主表将移除 {len(removed_chars)} 字：{''.join(removed_chars)}")
    preview = " ".join(f"{h}{c}" for h, c in removed_entries[:30])
    if len(removed_entries) > 30:
        preview += " …"
    print(f"辅表将移除 {len(removed_entries)} 条：{preview}")
    try:
        ans = input("从两张待录入表移除以上条目？(y/n): ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print("\n未移除")
        return
    if ans not in ('y', 'yes'):
        print("未移除")
        return
    _atomic_write_text(PENDING_FILE, new_main)
    _atomic_write_text(PENDING_PINYIN_FILE, "".join(new_aux))
    print(f"已移除：主表 {len(removed_chars)} 字、辅表 {len(removed_entries)} 条；"
          f"主表剩余 {len(main_chars) - len(removed_chars)} 字、辅表剩余 {len(new_aux)} 行")


def batch_add_entries():
    """批量录入汉字编码"""
    from_file = False
    pending_list = None
    while True:
        user_input = input("连续汉字: ").strip()
        if not user_input:
            return
        if user_input == 'txt':
            prepared = prepare_pending_txt_entry()
            if prepared is None:
                continue
            pending_list, count, full_dict = prepared
            from_file = True
            print(f"待录入拼音表 {count} 条：" + ' '.join(h + c for h, c in pending_list))
            break
        chinese_input = extract_chinese(user_input)
        if not chinese_input:
            print("全非中文,请重新输入:")
            continue
        break
    if pending_list is None:
        pending_list, count, full_dict = generate_pending_list(chinese_input)
    new_entries = []
    modified_entries = []
    hanzi_abc_map = {}
    for hanzi, abc_code in pending_list:
        if abc_code:
            if hanzi not in hanzi_abc_map:
                hanzi_abc_map[hanzi] = []
            if abc_code not in hanzi_abc_map[hanzi]:
                hanzi_abc_map[hanzi].append(abc_code)
    i = 0
    while i < count:
        hanzi, abc_code = pending_list[i]
        if abc_code:
            current_abc_list = hanzi_abc_map[hanzi]
            index = current_abc_list.index(abc_code)
            if abc_code == current_abc_list[0]:
                print(f"========{hanzi}========")
            position = f"{index + 1}/{len(current_abc_list)}"
            print(f"{position}", end="")
            existing_entries = []
            if abc_code in full_dict:
                for entry in full_dict[abc_code]:
                    existing_entries.append(entry)
            if existing_entries:
                print("存在")
                for entry_hanzi, entry_code in existing_entries:
                    print(f"***{entry_hanzi} {entry_code}***")
            else:
                print("暂无")
            d_code_input = input(f"{hanzi}{abc_code} 形码: ")
            if d_code_input == "a":
                i += 1
                new_entries.append((hanzi, abc_code))
                print(f"跳过{abc_code}")
                continue
            elif d_code_input == "e":
                i -= 1
                if i == -1:
                    return
                else:
                    hanzi, abc_code = pending_list[i]
                    print(f"返回{hanzi}{abc_code}")
                    continue
            full_code = abc_code + d_code_input
            check_list = []
            for entry in new_entries:
                if entry[1][:3] == abc_code:
                    check_list.append(entry)
            for entry in modified_entries:
                if entry[1][:3] == abc_code:
                    check_list.append(entry)
            for entry_hanzi, entry_code in existing_entries:
                modified = False
                for mod_entry in modified_entries:
                    if mod_entry[0] == entry_hanzi and mod_entry[1][:3] == abc_code:
                        modified = True
                        break
                if not modified:
                    check_list.append((entry_hanzi, entry_code))
            is_conflict = any(entry[1] == full_code and entry[0] != hanzi for entry in check_list)
            if is_conflict:
                full_code, modified_entries = handle_conflict(
                    hanzi, abc_code, check_list, full_code, modified_entries
                )
            print(hanzi, full_code)
            new_entries.append((hanzi, full_code))
        else:
            print(f"========{hanzi}========")
            print(f"{hanzi} 已编码完毕")
        i += 1
    abc_to_entries_dict = {}
    for entry in new_entries:
        abc_part = entry[1][:3] if len(entry[1]) >= 3 else entry[1]
        key = (entry[0], abc_part)
        abc_to_entries_dict[key] = entry
    new_entries = list(abc_to_entries_dict.values())
    original_entries = []
    if os.path.exists(DATA_FILE):
        with open(DATA_FILE, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if line:
                    parts = line.split(' ', 1)
                    if len(parts) == 2:
                        original_entries.append((parts[0], parts[1]))
    modified_map = {}
    for hanzi, full_code in modified_entries:
        abc_prefix = full_code[:3]
        modified_map[(hanzi, abc_prefix)] = full_code
    final_entries = []
    for hanzi, full_code in original_entries:
        abc_prefix = full_code[:3] if len(full_code) >= 3 else full_code
        key = (hanzi, abc_prefix)
        if key not in modified_map:
            final_entries.append((hanzi, full_code))
    for key, full_code in modified_map.items():
        hanzi = key[0]
        final_entries.append((hanzi, full_code))
    for hanzi, full_code in new_entries:
        final_entries.append((hanzi, full_code))
    temp_file = os.path.join(os.path.dirname(DATA_FILE), "dictionary_temp.txt")
    with open(temp_file, 'w', encoding='utf-8') as f:
        for hanzi, full_code in final_entries:
            f.write(f"{hanzi} {full_code}\n")
    try:
        single_count = process_file(temp_file, DATA_FILE)
        print(f"完成！汉字条目：{single_count}")
        os.remove(temp_file)
        if from_file:
            sync_pending_file(from_table=from_file)
    except ImportError:
        import subprocess
        subprocess.run(["python", "vgli.py"])
        if os.path.exists(temp_file):
            os.remove(temp_file)
