import datetime
import json
import re
from google import genai
from google.genai import types
from google.oauth2.service_account import Credentials
import gspread
import pandas as pd
from PIL import Image
import streamlit as st

# --- 1. ページ設定 ---
st.set_page_config(page_title="圧下記録 写メ転記", layout="centered")
st.title("📸 圧下記録 写メ自動転記")

# --- 2. Secrets（鍵情報）の読み込み ---
GEMINI_API_KEY = st.secrets["GEMINI_API_KEY"]
SPREADSHEET_ID = st.secrets["SPREADSHEET_ID"]

client = genai.Client(api_key=GEMINI_API_KEY)


def get_spreadsheet():
    scopes = ["".join(["https://www.", "googleapis", ".com/auth/spreadsheets"])]
    creds_dict = dict(st.secrets["gcp_service_account"])
    creds_dict["private_key"] = creds_dict["private_key"].replace("\\n", "\n")
    creds = Credentials.from_service_account_info(creds_dict, scopes=scopes)
    gc = gspread.authorize(creds)
    return gc.open_by_key(SPREADSHEET_ID)


def normalize_thick(val):
    s = str(val).strip()
    if s.replace(".", "", 1).isdigit():
        f = float(s)
        return str(int(f)) if f.is_integer() else str(f)
    return s


def load_tana_master_from_sheet2(ss):
    """スプレッドシートの2ページ目から棚番一覧をリアルタイムで読み込む"""
    tana_map = {}
    try:
        sheet2 = ss.get_worksheet(1)
        rows = sheet2.get_all_values()
        for row in rows:
            for start_idx in (3, 2):
                if len(row) >= start_idx + 5:
                    tana = str(row[start_idx]).strip()
                    if tana and re.match(r"^[JK]\d{3}$", tana):
                        steel = str(row[start_idx + 1]).strip()
                        finish = str(row[start_idx + 2]).strip()
                        thick = normalize_thick(row[start_idx + 3])
                        width = str(row[start_idx + 4]).strip()
                        tana_map[(steel, finish, thick, width)] = tana
                        break
    except Exception as e:
        st.warning(f"2ページ目の棚番一覧読み込み中に警告: {e}")
    return tana_map


SHOSHA_LIST = ["月星", "ナス", "NS", "阪和", "山伸", "東邦"]
MAKER_LIST = ["山口周南", "日鉄鹿島", "JFE(西宮)", "冶金川崎", "JFE(千葉)"]


def clean_coil_no(raw_coil):
    """コイル番号の先頭に商社名（誤読含む）が付いていたら除去する"""
    s = str(raw_coil).strip()
    pattern = r"^(月星|ナス|NS|阪和|山伸|東邦|栗野|ﾅｽ|ﾄｳﾎｳ)\s*"
    return re.sub(pattern, "", s, flags=re.IGNORECASE).strip()


def fix_akka_decimal(val):
    """小数点見落とし（例: 4 -> 0.4, 39 -> 0.39）を補正"""
    s = str(val).strip()
    if not s:
        return ""
    try:
        f = float(s)
        abs_f = abs(f)
        sign = -1 if f < 0 else 1
        if abs_f >= 10:
            return str(round(sign * (abs_f / 100.0), 3))
        if abs_f >= 1.5 and float(abs_f).is_integer():
            return str(round(sign * (abs_f / 10.0), 3))
        return s
    except ValueError:
        return s


def keep_raw_or_nashi(val):
    """記述はそのまま残し、未記入または「/」だけなら「無し」にする"""
    s = str(val).strip()
    if not s or s in ["/", "／", "なし", "無し"]:
        return "無し"
    return s.replace("／", "/")


def prevent_sheet_date(val):
    """1/7 や 5/2 がスプレッドシートで日付に自動変換されるのを防ぐ"""
    s = keep_raw_or_nashi(val)
    if re.match(r"^\d+\s*[-/]\s*\d+$", s):
        return "'" + s
    return s


def normalize_yori_or_end(raw_val):
    """「寄り/エンド処理」1マスをそのまま返し、押印・済は「終」、空欄・/は「無し」"""
    s = str(raw_val).strip()
    if not s or s in ["/", "／", "なし", "無し"]:
        return "無し"
    if any(
        tok in s for tok in ["終", "済", "印", "押印", "判子", "ハンコ", "記入あり"]
    ):
        return "終"
    return s.replace("／", "/")


# --- 3. スマホ操作UI ---
selected_date = st.date_input(
    "記録日を選択（カレンダー）", value=datetime.date.today()
)
target_date_str = f"{selected_date.month}/{selected_date.day}"
sheet_date_str = selected_date.strftime("%Y/%m/%d")

st.caption(
    f"🔍 記録表から「{target_date_str}」の列をすべて抽出し、「{sheet_date_str}」として下段に追記します"
)

uploaded_file = st.file_uploader(
    "記録表を写メる・選ぶ", type=["jpg", "jpeg", "png"]
)

if "extracted_df" not in st.session_state:
    st.session_state.extracted_df = None

if uploaded_file:
    image = Image.open(uploaded_file)
    st.image(image, caption="送信画像", use_container_width=True)

    if st.button(
        f"① 写メから「{target_date_str}」のデータを読み取る",
        type="primary",
        use_container_width=True,
    ):
        with st.spinner("手書き数値と症状を1列ずつ解析中..."):
            prompt = f"""
            この手書きの「圧下・歪み記録表」から、記録日が「{target_date_str}」の縦列データをすべて抽出してください。

            【重要ルール1：複数回の分離と端材重量の扱い】
            - 同じ日付「{target_date_str}」の中に「1回目」「2回目」「3回目」…と複数の試行（縦列）が書かれている場合は、必ず試行回数ごとに別々のJSONオブジェクト（別行）に分けて出力してください。
            - 「端材」は、その日のトータルとして特定の1列にだけ書かれています。書かれている該当の1列にだけ数値を入れて、他の回数列の端材は必ず空文字 "" にしてください。

            【重要ルール2：圧下調整と現在傾斜値の配置】
            - 記録表の圧下調整欄は上から順に 5, 4, 3, 2, 1 の行順で並んでいます。必ず上から順に読み取り、対応するキーに入れてください。
              1行目: 5 (DS側耳) -> 上から1行目_圧下5
              2行目: 4 (DS側クォーター) -> 上から2行目_圧下4
              3行目: 3 (C) -> 上から3行目_圧下3
              4行目: 2 (WS側クォーター) -> 上から4行目_圧下2
              5行目: 1 (WS側耳) -> 上から5行目_圧下1
            - 出側(現在傾斜値)・入側(現在傾斜値)は進行方向の現在値です。書式は変えず、書かれた通りにそのまま読み取ってください。
            - 手書きの「.2」は「0.2」、「-.3」は「-0.3」のように正確な小数表記にし、小数点とマイナス符号（-）を見落とさないでください。

            【重要ルール3：基本情報・寄り/エンド処理・症状のそのまま転写】
            - J9xx や K9xx（JまたはK＋3桁数字）は「棚番（棚版）」なので、「棚番」欄へ入れ、絶対に「コイル番号」欄には入れないでください。
            - コイル番号欄の先頭に商社名（例：「NS K6AS 095A」）がある場合は、「商社」欄へ入れ、「コイル番号」には純粋な番号のみを出力してください。
            - 商社は次の6つから選択: {SHOSHA_LIST}
            - メーカーは次の5つから選択（かしま/鹿島→日鉄鹿島、周南/山口→山口周南、西宮→JFE(西宮)、川崎→冶金川崎、千葉→JFE(千葉)）: {MAKER_LIST}
            - 「寄り/エンド処理」行は、仕掛り中なら寄り表記（1/7、5/2、3＜8、12＞5 など）が書かれ、エンド処理済なら同じマスに「終」または判子押印が入ります。見えた通りそのまま「寄り_エンド処理」へ出力してください（判子が押されていれば "押印"、未記入や/だけなら "無し"）。
            - 症状欄の記述（波/大、波/小、継/跳、継/山、平/、跳/、上/、下/、反/、両/、上小/下大、上大/下小、1/7、5/2、3＜8、12＞5、U/U、∩/∩、ー、\\、へ、へ逆、1、5、1/大、R/15、つ/13 など）は文章へ変換せず、書かれた通りの短い記号でそのまま出力してください。
            - 未記入または斜線「/」だけのマスは「無し」にしてください。
            - 仕上げの「No4」「No.4」は「№4」に統一してください。


                        出力は以下のJSONリスト形式のみにしてください。

            [
              {{
                "鋼種": "304や430など",
                "仕上": "2B, №4, MD, BAなど",
                "板厚": "1.5など",
                "幅": "記載なければ1000",
                "商社": "月星, ナス, NS, 阪和, 山伸, 東邦 のいずれか",
                "コイル番号": "先頭の商社名や棚番を除いた純粋なコイル番号のみ",
                "棚番": "J9xx や K9xx の記載があればその値、なければ空文字",
                "メーカー": "山口周南, 日鉄鹿島, JFE(西宮), 冶金川崎, JFE(千葉) のいずれか",
                "端材": "その列に直接書かれている場合のみ数値、他は空文字",
                "回数": "1回目, 2回目, 3回目など",
                "上から1行目_圧下5": "5番（DS側耳）の数値",
                "上から2行目_圧下4": "4番（DS側クォーター）の数値",
                "上から3行目_圧下3": "3番（C）の数値",
                "上から4行目_圧下2": "2番（WS側クォーター）の数値",
                "上から5行目_圧下1": "1番（WS側耳）の数値",
                "傾斜値_出側": "出側(現在傾斜値)の記述そのまま（なければ空文字）",
                "傾斜値_入側": "入側(現在傾斜値)の記述そのまま（なければ空文字）",
                "耳波1番": "ラベル「耳(1番)」の記述そのまま（未記入や/だけなら無し）",
                "耳波5番": "ラベル「耳(5番)」の記述そのまま（未記入や/だけなら無し）",
                "膨らみ": "ラベル「膨らみ」の記述そのまま（未記入や/だけなら無し）",
                "反り": "ラベル「反り」の記述そのまま（未記入や/だけなら無し）",
                "寄り_エンド処理": "ラベル「寄り/エンド処理」の記述そのまま（判子押印なら「押印」、未記入や/だけなら「無し」）",
                "カット断面": "ラベル「カット断面」の記述そのまま（未記入や/だけなら無し）",
                "レベラー前断面": "ラベル「レベラー前断面」の記述そのまま（未記入や/だけなら無し）",
                "ルーパー": "ラベル「ルーパー」の記述そのまま（未記入や/だけなら無し）",
                "ビニール前": "ラベル「ビニール前」の記述そのまま（未記入や/だけなら無し）",
                "ビニールガイド": "ラベル「ビニールガイド」の記述そのまま（1、5、1/大など。未記入や/だけなら無し）",
                "内径座屈": "ラベル「内径座屈」の記述そのまま（R/15、つ/13など座屈型/最大浮き量。未記入や/だけなら無し）",
                "板": "下部OK判定欄の記号（〇, △, ×）"
              }}
            ]
            """
            
            response = client.models.generate_content(
                model="gemini-3.5-flash-lite",
                contents=(prompt, image),
                config=types.GenerateContentConfig(
                    response_mime_type="application/json"
                ),
            )
            rows_data = json.loads(response.text)
            if not rows_data:
                st.warning(f"「{target_date_str}」のデータが見つかりませんでした。")
                st.session_state.extracted_df = None
            else:
                formatted_rows = []
                for r in rows_data:
                    row_clean = {
                        "鋼種": r.get("鋼種", ""),
                        "仕上": r.get("仕上", ""),
                        "板厚": r.get("板厚", ""),
                        "幅": r.get("幅", "1000"),
                        "商社": r.get("商社", ""),
                        "コイル番号": clean_coil_no(r.get("コイル番号", "")),
                        "棚番": r.get("棚番", ""),
                        "メーカー": r.get("メーカー", ""),
                        "端材": r.get("端材", ""),
                        "回数": r.get("回数", ""),
                        "圧下1": fix_akka_decimal(r.get("上から5行目_圧下1", "")),
                        "圧下2": fix_akka_decimal(r.get("上から4行目_圧下2", "")),
                        "圧下3": fix_akka_decimal(r.get("上から3行目_圧下3", "")),
                        "圧下4": fix_akka_decimal(r.get("上から2行目_圧下4", "")),
                        "圧下5": fix_akka_decimal(r.get("上から1行目_圧下5", "")),
                        "傾斜値_出側": r.get("傾斜値_出側", ""),
                        "傾斜値_入側": r.get("傾斜値_入側", ""),
                        "耳波1番": keep_raw_or_nashi(r.get("耳波1番", "")),
                        "耳波5番": keep_raw_or_nashi(r.get("耳波5番", "")),
                        "膨らみ": keep_raw_or_nashi(r.get("膨らみ", "")),
                        "反り": keep_raw_or_nashi(r.get("反り", "")),
                        "寄り/エンド処理": normalize_yori_or_end(
                            r.get("寄り_エンド処理", "")
                        ),
                        "カット断面": keep_raw_or_nashi(r.get("カット断面", "")),
                        "レベラー前断面": keep_raw_or_nashi(
                            r.get("レベラー前断面", "")
                        ),
                        "ルーパー": keep_raw_or_nashi(r.get("ルーパー", "")),
                        "ビニール前": keep_raw_or_nashi(r.get("ビニール前", "")),
                        "ビニールガイド": keep_raw_or_nashi(
                            r.get("ビニールガイド", "")
                        ),
                        "内径座屈": keep_raw_or_nashi(r.get("内径座屈", "")),
                        "板": r.get("板", ""),
                    }
                    formatted_rows.append(row_clean)

                if len(formatted_rows) > 1:
                    hazai_vals = [
                        str(x["端材"]).strip()
                        for x in formatted_rows
                        if str(x["端材"]).strip() != ""
                    ]
                    if len(hazai_vals) > 1 and len(set(hazai_vals)) == 1:
                        for i in range(len(formatted_rows) - 1):
                            formatted_rows[i]["端材"] = ""

                st.session_state.extracted_df = pd.DataFrame(formatted_rows)


# --- 4. スマホ画面での確認・修正＆転記確定 ---
if st.session_state.extracted_df is not None:
    df = st.session_state.extracted_df.copy()
    st.subheader(f"② 読み取り確認（計 {len(df)} 行）")
    st.caption("記録表1枚で共通の項目（修正すると全行に一括反映）")

    c1, c2, c3 = st.columns(3)
    with c1:
        common_steel = st.text_input(
            "鋼種（材質）",
            value=str(df.loc[0, "鋼種"]).strip() if "鋼種" in df.columns else "",
        )
    with c2:
        common_finish = st.text_input(
            "仕上",
            value=str(df.loc[0, "仕上"]).strip() if "仕上" in df.columns else "",
        )
    with c3:
        common_thick = st.text_input(
            "板厚",
            value=str(df.loc[0, "板厚"]).strip() if "板厚" in df.columns else "",
        )

    c4, c5, c6 = st.columns(3)
    with c4:
        default_w = str(df.loc[0, "幅"]).strip() if "幅" in df.columns else "1000"
        common_width = st.text_input("幅", value=default_w or "1000")
    with c5:
        common_coil = st.text_input(
            "コイル番号",
            value=(
                str(df.loc[0, "コイル番号"]).strip()
                if "コイル番号" in df.columns
                else ""
            ),
        )

    with c6:
        init_tana = str(df.loc[0, "棚番"]).strip() if "棚番" in df.columns else ""
        common_tana = st.text_input("棚番（空欄なら自動補完）", value=init_tana)

    c7, c8 = st.columns(2)
    with c7:
        detected_shosha = (
            str(df.loc[0, "商社"]).strip() if "商社" in df.columns else ""
        )
        shosha_options = SHOSHA_LIST + ["その他"]
        default_s_idx = (
            shosha_options.index(detected_shosha)
            if detected_shosha in SHOSHA_LIST
            else len(SHOSHA_LIST)
        )
        selected_shosha = st.selectbox(
            "🏢 商社", shosha_options, index=default_s_idx
        )
    with c8:
        detected_maker = (
            str(df.loc[0, "メーカー"]).strip() if "メーカー" in df.columns else ""
        )
        maker_options = MAKER_LIST + ["その他"]
        default_m_idx = (
            maker_options.index(detected_maker)
            if detected_maker in MAKER_LIST
            else len(MAKER_LIST)
        )
        selected_maker = st.selectbox(
            "🏭 メーカー", maker_options, index=default_m_idx
        )

    common_cols = [
        "鋼種",
        "仕上",
        "板厚",
        "幅",
        "商社",
        "コイル番号",
        "棚番",
        "メーカー",
    ]

    row_cols = [c for c in df.columns if c not in common_cols]
    edited_df = st.data_editor(df[row_cols], num_rows="dynamic")

    if st.button(
        "③ スプレッドシートの下段に新規転記",
        type="primary",
        use_container_width=True,
    ):
        with st.spinner("2ページ目の棚番一覧を照合して転記中..."):
            ss = get_spreadsheet()
            sheet1 = ss.get_worksheet(0)
            tana_master = load_tana_master_from_sheet2(ss)

            coil_no = clean_coil_no(common_coil)
            last3 = coil_no[-3:] if len(coil_no) >= 3 else coil_no
            steel = str(common_steel).strip()
            finish = str(common_finish).strip()
            thick = normalize_thick(common_thick)
            width = str(common_width).strip() or "1000"
            tana = str(common_tana).strip() or tana_master.get(
                (steel, finish, thick, width), ""
            )

            records = edited_df.fillna("").to_dict(orient="records")
            existing_col_b = sheet1.col_values(2)
            next_row = len(existing_col_b) + 1

            for r in records:
                row_31 = [
                    last3,
                    steel,
                    finish,
                    thick,
                    width,
                    selected_shosha,
                    coil_no,
                    tana,
                    selected_maker,
                    sheet_date_str,
                    r.get("端材", ""),
                    r.get("回数", ""),
                    r.get("圧下1", ""),
                    r.get("圧下2", ""),
                    r.get("圧下3", ""),
                    r.get("圧下4", ""),
                    r.get("圧下5", ""),
                    r.get("傾斜値_出側", ""),
                    r.get("傾斜値_入側", ""),
                    prevent_sheet_date(r.get("耳波1番", "")),
                    prevent_sheet_date(r.get("耳波5番", "")),
                    prevent_sheet_date(r.get("膨らみ", "")),
                    prevent_sheet_date(r.get("反り", "")),
                    prevent_sheet_date(
                        normalize_yori_or_end(r.get("寄り/エンド処理", ""))
                    ),
                    prevent_sheet_date(r.get("カット断面", "")),
                    prevent_sheet_date(r.get("レベラー前断面", "")),
                    prevent_sheet_date(r.get("ルーパー", "")),
                    prevent_sheet_date(r.get("ビニール前", "")),
                    prevent_sheet_date(r.get("ビニールガイド", "")),
                    prevent_sheet_date(r.get("内径座屈", "")),
                    r.get("板", ""),
                ]
                sheet1.update(
                    f"A{next_row}:AE{next_row}",
                    [row_31],
                    value_input_option="USER_ENTERED",
                )
                next_row += 1

            st.balloons()
            st.success(f"{len(records)}行を転記しました！")
            st.session_state.extracted_df = None
