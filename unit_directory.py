"""Executable routing candidates transcribed from the supplied unit directory."""

from dataclasses import dataclass
import re
import unicodedata


@dataclass(frozen=True)
class Unit:
    name: str
    department: str
    responsibilities: str
    review_note: str = ""
    routable: bool = True


# The source describes itself as a preliminary summary, not an approved routing
# table. Preserve its caveats alongside the exact candidate wording.
SOURCE_NOTE = (
    "此名錄是初分用摘要，並非完整官方分文權責表；單位代碼、現行組名及"
    "職掌仍應以主管核定名錄與公文系統為準。"
)

UNIT_DIRECTORY = (
    Unit("教務處／註冊組", "教務處", "大學部招生試務、學籍、註冊、選課及成績紀錄、證明、學則"),
    Unit("教務處／研究生教務組", "教務處", "研究所招生、學籍、註冊、成績、學位考試及相關教務"),
    Unit("教務處／課務組", "教務處", "課程規劃、排課、教室調度、教學鐘點、調補課、課程評量"),
    Unit("教務處／綜合業務組", "教務處", "招生行銷、招生宣傳、教學相關補助行政、出版與學分學程行政"),
    Unit("教務處／教學發展中心", "教務處", "教師及助教增能、創新教學、學生學習支持"),
    Unit("學生事務處／生活輔導組", "學生事務處", "宿舍、助學金、學雜費減免、貸款、學生保險、兵役、請假、生活輔導"),
    Unit("學生事務處／學生活動組", "學生事務處", "社團、學生自治、活動、營隊、校慶及畢業典禮相關業務"),
    Unit("學生事務處／衛生保健組", "學生事務處", "學生健康檢查、健康促進、疾病預防、衛生服務"),
    Unit("學生事務處／諮商輔導組", "學生事務處", "心理諮商、輔導、心理健康支持、特殊輔導需求"),
    Unit("學生事務處／就業輔導組", "學生事務處", "職涯、徵才、就業媒合、就業輔導"),
    Unit(
        "學生事務處／軍訓室", "學生事務處", "全民國防、軍訓相關工作",
        "校安及兵役實際窗口依生活輔導組分工確認。",
    ),
    Unit("原住民族學生資源中心", "學生事務處", "原住民族學生的文化、生活、學習及資源支持"),
    Unit("總務處／文書組", "總務處", "總收發、分文、檔案管理、公文交換及用印"),
    Unit("總務處／事務組", "總務處", "一般庶務、採購相關、警衛保全、校園環境及公用事務"),
    Unit("總務處／營繕組", "總務處", "建築、公共工程、機電及校舍修繕工程"),
    Unit("總務處／保管組", "總務處", "國有財產、動產不動產登記、盤點、報廢及校產管理"),
    Unit("總務處／出納組", "總務處", "款項收納、支付、匯款、現金及有價證券等出納作業"),
    Unit(
        "研究發展處／人才推升中心", "研究發展處", "研究人才培育、延攬與提升研發人才相關業務",
        "專案依現行職掌確認。",
    ),
    Unit("研究發展處／計畫業務服務中心", "研究發展處", "政府補助及研究計畫徵求、申請、行政管理、展延、結案等"),
    Unit("研究發展處／貴重儀器中心", "研究發展處", "共同研究儀器、操作服務、儀器預約與管理"),
    Unit(
        "研究發展處／學術推展中心", "研究發展處", "學術研究發展、學術交流及獎勵推動",
        "特聘、升等依人事權責區分。",
    ),
    Unit("產學營運處／企業服務中心", "產學營運處", "企業需求媒合、產學合作計畫與企業合作服務"),
    Unit("產學營運處／創新育成中心", "產學營運處", "新創團隊、創業輔導、育成、創業資源"),
    Unit("產學營運處／智財技轉中心", "產學營運處", "研發成果管理、專利、授權、技轉及收益；內部分工包含專利組／技轉組"),
    Unit(
        "產學營運處／國際產學聯盟推動辦公室", "產學營運處", "國際產學聯盟、跨國產業合作",
        "任務窗口需確認。",
    ),
    Unit("國際事務處／國際合作組", "國際事務處", "校際國際交流、交換學生、MOU、全球合作與外賓接待"),
    Unit("國際事務處／國際學生組", "國際事務處", "外籍學生生活、簽證諮詢、保險、國際學生獎學金與文化交流"),
    Unit("秘書室／綜合業務組", "秘書室", "校級行政綜合協調、校務幕僚及會議事務"),
    Unit("秘書室／公共關係組", "秘書室", "媒體聯繫、校級新聞與形象宣傳、對外公關"),
    Unit("秘書室／校友服務組", "秘書室", "校友聯繫、校友活動及募款相關"),
    Unit("人事室／第一組", "人事室", "教師聘任升等、資格審查、敘薪，職員任免、約用人員、計畫聘僱"),
    Unit("人事室／第二組", "人事室", "差勤、考績、獎懲、福利、退休撫卹、教職員申訴及保障、停解聘"),
    Unit("主計室／歲計組", "主計室", "概預算、年度預算及動支審核、經費控管", "依計畫類型細分。"),
    Unit("主計室／會計組", "主計室", "帳務、傳票、收支憑證、計畫經費審核與結報", "依實際分工確認。"),
    Unit("電子計算機中心／作業組", "電子計算機中心", "骨幹及無線網路、DNS、電子郵件、VPN、網路安全事件、校級網站平台"),
    Unit("電子計算機中心／系統支援組", "電子計算機中心", "校務行政、招生、選課、學籍、Moodle、資訊系統開發及維運"),
    Unit("電子計算機中心／技術諮詢推廣組", "電子計算機中心", "資訊安全制度、個資保護技術、電腦教室、授權軟體、資訊諮詢"),
    Unit(
        "電子計算機中心／科技服務組", "電子計算機中心", "授權軟體、ISMS、電腦教室等",
        "名錄標示為任務編組，且與技術諮詢推廣組職掌重疊；正式分文須確認。",
    ),
    Unit("環境保護暨安全衛生室／企劃組", "環境保護暨安全衛生室", "防災、消防、職災通報、環安委員會、政策規劃"),
    Unit("環境保護暨安全衛生室／環境保護組", "環境保護暨安全衛生室", "空水廢毒、毒化物、危害廢棄物、資源回收、綠色採購申報"),
    Unit(
        "環境保護暨安全衛生室／安全衛生組", "環境保護暨安全衛生室",
        "職業安全衛生、實驗室安全、一般化學品、輻射、生物安全、員工健康檢查",
        "組織圖另寫「安全與衛生組」；不得自行視為核定別名，依正式名錄確認。",
    ),
    Unit("圖書館／採編組", "圖書館", "館藏採購、圖書編目、贈書、館藏資源相關"),
    Unit("圖書館／典閱組", "圖書館", "借還書、館藏流通、閱覽空間與讀者服務"),
    Unit(
        "圖書館／參考諮詢組", "圖書館", "資料庫檢索、文獻諮詢、館際合作等",
        "近期公告亦見「參考服務組」；現行組名及分工需確認。",
    ),
    Unit(
        "圖書館／系統資訊組", "圖書館", "圖書館資訊系統、數位論文、機構典藏與電子資源技術支援",
        "與參考服務可能重疊。",
    ),
    Unit(
        "永續發展與校務研究中心／永續發展與社會實踐推動組",
        "永續發展與校務研究中心", "SDGs、USR、永續政策、社會實踐與永續績效",
    ),
    Unit(
        "永續發展與校務研究中心／校務研究與策略研擬組",
        "永續發展與校務研究中心", "IR、校務資料分析、校務策略與決策支持",
    ),
    Unit(
        "永續發展與校務研究中心／重點計畫推動與管理組",
        "永續發展與校務研究中心", "校級重點計畫、高教深耕、計畫績效與管理",
        "業務仍可能由專責中心執行。",
    ),
    Unit("校長室／副校長室", "校長室／副校長室", "校級決策、督導與授權事項", "一般來文不預設直送。"),
    Unit("稽核室", "稽核室", "校務基金內部稽核、稽核佐證、缺失改善追蹤"),
    Unit("新竹分部／綜合行政組", "新竹分部", "新竹分部所在地行政、校區業務協調"),
    Unit("華夏校區辦公室／綜合行政組", "華夏校區辦公室", "華夏校區行政與校區協調", "任務編組。"),
    Unit("語言中心／教學組", "語言中心", "共同英外語、華語及語言教學"),
    Unit("語言中心／行政業務組", "語言中心", "語言中心行政、課程相關服務與行政協調"),
    Unit("體育室／教學研究組", "體育室", "體育教學、體育課程"),
    Unit("體育室／競賽活動組", "體育室", "運動競賽、校隊及體育活動"),
    Unit("體育室／場地器材組", "體育室", "體育場地、器材與場館使用"),
    Unit("雙語教育推動辦公室／學生學習組", "雙語教育推動辦公室", "英語能力及學習支持、英語檢定"),
    Unit("雙語教育推動辦公室／EMI研究組", "雙語教育推動辦公室", "EMI 教學研究及評估"),
    Unit("雙語教育推動辦公室／教師增能組", "雙語教育推動辦公室", "英語授課教師增能"),
    Unit("雙語教育推動辦公室／跨校合作組", "雙語教育推動辦公室", "雙語教育跨校交流、合作"),
    Unit("推廣教育學院", "推廣教育學院", "推廣教育、在職及非學位課程等", "實際組別需名錄確認。"),
    Unit("臺巴計畫辦公室", "臺巴計畫辦公室", "臺巴科技大學計畫相關專案", "教學、學務等按專案內部分工。"),
    Unit(
        "校級研究中心／各學院系所", "校級研究中心／各學院系所",
        "指定領域研究或教學單位、專業活動、系所特定行政",
        "名錄未列具體單位名稱；必須由人員依校方名錄確認。", routable=False,
    ),
    Unit(
        "性別平等教育委員會等專責委員會", "性別平等教育委員會等專責委員會",
        "依案件屬性、法定程序及授權人工分派",
        "不可當一般行政組猜測；須依案件程序及授權人工分派。", routable=False,
    ),
)

UNIT_BY_NAME = {unit.name: unit for unit in UNIT_DIRECTORY}
UNIT_NAMES = tuple(unit.name for unit in UNIT_DIRECTORY if unit.routable)
UNIT_RESPONSIBILITIES = {
    unit.name: unit.responsibilities for unit in UNIT_DIRECTORY if unit.routable
}


def unit_hierarchy(name: str) -> tuple[str | None, str | None]:
    unit = UNIT_BY_NAME.get(name)
    if not unit or not unit.routable:
        return None, None
    if unit.name == unit.department:
        return unit.department, None
    prefix = f"{unit.department}／"
    division = unit.name[len(prefix):] if unit.name.startswith(prefix) else unit.name
    return unit.department, division

_CJK_OR_WORD = re.compile(r"[\u3400-\u9fffA-Za-z0-9]+")


def _normalize(value: str) -> str:
    return "".join(
        character for character in unicodedata.normalize("NFKC", value).casefold()
        if not character.isspace()
    )


def _terms(value: str) -> list[str]:
    return [term for term in _CJK_OR_WORD.findall(_normalize(value)) if len(term) >= 2]


def _bigrams(value: str) -> set[str]:
    text = _normalize(value)
    return {text[index:index + 2] for index in range(len(text) - 1)}


def search_units(query: str, *, limit: int = 8) -> list[Unit]:
    """Return a bounded, deterministic shortlist using source responsibility text."""
    if not isinstance(query, str) or not query.strip() or limit < 1:
        return []

    terms = _terms(query)
    query_bigrams = _bigrams(query)
    ranked: list[tuple[int, str, Unit]] = []
    for unit in UNIT_DIRECTORY:
        if not unit.routable:
            continue
        searchable = f"{unit.name} {unit.responsibilities}"
        normalized = _normalize(searchable)
        exact_hits = sum(4 for term in terms if term in normalized)
        overlap = len(query_bigrams & _bigrams(searchable))
        score = exact_hits + overlap
        if exact_hits or overlap >= 2:
            ranked.append((score, unit.name, unit))
    ranked.sort(key=lambda result: (-result[0], result[1]))
    return [unit for _, _, unit in ranked[:limit]]


def unit_payload(unit: Unit) -> dict[str, str]:
    payload = {
        "name": unit.name,
        "department": unit.department,
        "responsibilities": unit.responsibilities,
    }
    if unit.review_note:
        payload["review_note"] = unit.review_note
    return payload
