import streamlit as st
from google import genai
from google.genai import types
from PIL import Image
import json
import datetime
import re
import pandas as pd
import gspread
from google.oauth2.service_account import Credentials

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

def load_tana_master_from_sheet2(ss):
    """スプレッドシートの2ページ目から棚番一覧をリアルタイムで読み込む"""
    tana_map = {}
    try:
        sheet2 = ss.get_worksheet(1)
        rows = sheet2.get_all_values()
        for row in rows:
            # 2ページ目の列構成: D列(index 3)=棚番, E列(4)=鋼種, F列(5)=仕上, G列(6)=板厚, H列(7)=幅
            if len(row) >= 8:
                tana = str(row[3]).strip()
                steel = str(row[4]).strip()
                finish = str(row[5]).strip()
                thick = str(row[6]).strip()
                width = str(row[7]).strip()
                # 棚番がJまたはKで始まる有効な行のみ登録
                if tana and (tana.startswith("J") or tana.startswith("K")):
                    # 板厚の表記ゆれ（1.0 と 1 など）を吸収
                    thick_norm = str(float(thick)) if thick.replace(".", "", 1).isdigit() else thick
                    if thick_norm.endswith(".0"):
                        thick_norm = thick_norm[:-2]
                    tana_map[(steel, finish, thick_norm, width)] = tana
    except Exception as e:
        st.warning(f"2ページ目の棚番一覧読み込み中に警告: {e}")
    return tana_map

# マスターリスト（Googleフォーム準拠）
SHOSHA_LIST = ["月星", "ナス", "NS", "阪和", "山伸", "東邦"]
MAKER_LIST = ["山口周南", "日鉄鹿島", "JFE(西宮)", "冶金川崎", "JFE(千葉)"]

def clean_coil_no(raw_coil):
    """コイル番号の先頭に商社名（誤読含む）が付いていたら除去する"""
    s = str(raw_coil).strip()
    pattern = r"^(月星|ナス|NS|阪和|山伸|東邦|栗野|ﾅｽ|ﾄｳﾎｳ)\s*"
    return re.sub(pattern, "", s, flags=re.IGNORECASE).strip()

def normalize_thick(val):
    s = str(val).strip()
    if s.replace(".", "", 1).isdigit():
        f = float(s)
        return str(int(f)) if f.is_integer() else str(f)
    return s

# --- 3. スマホ操作UI ---
selected_date = st.date_input("記録日を選択（カレンダー）", value=datetime.date.today())
target_date_str = f"{selected_date.month}/{selected_date.day}"
sheet_date_str = selected_date.strftime("%Y/%m/%d")

st.caption(f"🔍 記録表から「{target_date_str}」の列をすべて抽出し、「{sheet_date_str}」として下段に追記します")

uploaded_file = st.file_uploader("記録表を写メる・選ぶ", type=["jpg", "jpeg", "png"])

if "extracted_df" not in st.session_state:
    st.session_state.extracted_df = None

if uploaded_file:
    image = Image.open(uploaded_file)
    st.image(image, caption="送信画像", use_container_width=True)

    if st.button(f"① 写メから「{target_date_str}」のデータを読み取る", type="primary", use_container_width=True):
        with st.spinner("手書き数値と症状を1列ずつ解析中..."):
            prompt = f"""
            この手書きの「圧下・歪み記録表」から、記録日が「{target_date_str}」の縦列データをすべて抽出してください。

            【重要ルール1：複数回の分離】
            同じ日付「{target_date_str}」の中に「1回目」「2回目」「3回目」…と複数の試行（縦列）が書かれている場合は、絶対に1つにまとめず、試行回数ごとに別々のJSONオブジェクト（別行）に分けて出力してください。

            【重要ルール2：コイル番号と商社の分離】
            - 記録表の「コイル番号」欄には、先頭に商社名（例：「NS K6AS 095A」「月星 12345」「東邦 2937 901 KJ」）が一緒に書かれています。
            - 先頭の商社名部分は「商社」欄へ入れ、「コイル番号」欄には**商社名を除いた純粋なコイル番号のみ**を出力してください。
            - 商社は次の6つの中から最も近い正式名称に変換してください: {SHOSHA_LIST}
            - メーカーは次の5つの中から最も近い正式名称に変換してください（例：かしま/鹿島→日鉄鹿島、周南/山口→山口周南、西宮→JFE(西宮)、川崎→冶金川崎、千葉→JFE(千葉)）: {MAKER_LIST}

            【重要ルール3：行ズレの厳禁と表記ルール】
            左端にある項目名（5番〜1番の圧下、傾斜値、耳波1番、耳波5番、膨らみ、反り、寄り、カット断面、U字、レベラー前断面、うねり、ルーパー、ビニール前、OK判定）の横の罫線を正確にたどり、上下の行と絶対にズレないように読み取ってください。
            - 圧下調整の欄は上から順に「5番、4番、3番、2番、1番」の並びになっていることが多いので、左端の番号ラベルを必ず確認して対応する「圧下1」〜「圧下5」に入れてください。
            - 「寄り」欄の「1-8」や「1-1」などの表記は、日付ではなく「1番8ミリ」「1番1ミリ」のようにミリ表記にしてください。
            - 斜線「/」のみのマスは「なし」としてください。
            - 手書きの「.2」は「0.2」、「-.3」は「-0.3」のように正確な数値表記にし、マイナス符号（-）を見落とさないでください。
            - 仕上げの「No4」「No.4」は「№4」に統一してください。

            出力は以下のJSONリスト形式のみにしてください。

            [
              {{
                "鋼種": "304や430など（上部共通欄から取得）",
                "仕上": "2B, №4, MD, BAなど（上部共通欄から取得）",
                "板厚": "1.5など（上部共通欄から取得）",
                "幅": "記載なければ1000",
                "商社": "月星, ナス, NS, 阪和, 山伸, 東邦 のいずれか",
                "コイル番号": "先頭の商社名を除いた純粋なコイル番号のみ",
                "メーカー": "山口周南, 日鉄鹿島, JFE(西宮), 冶金川崎, JFE(千葉) のいずれか",
                "端材": "記載あれば数値、なければ空文字",
                "回数": "1回目, 2回目, 3回目など",
                "圧下1": "ラベル「1番」の数値",
                "圧下2": "ラベル「2番」の数値",
                "圧下3": "ラベル「3番」の数値",
                "圧下4": "ラベル「4番」の数値",
                "圧下5": "ラベル「5番」の数値",
                "傾斜値_出側": "ラベル「出側」の数値（なければ空文字）",
                "傾斜値_入側": "ラベル「入側」の数値（なければ空文字）",
                "耳波1番": "ラベル「耳波(1番)」の値（/はなし）",
                "耳波5番": "ラベル「耳波(5番)」の値（/はなし）",
                "膨らみ": "ラベル「膨らみ」の値（/はなし）",
                "反り": "ラベル「反り」の値（/はなし）",
                "寄り": "ラベル「寄り」の値（/はなし）",
                "カット断面": "ラベル「カット断面」の値",
                "U字": "ラベル「U字」の値（/はなし）",
                "レベラー前断面": "ラベル「レベラー前断面」の値",
                "うねり": "ラベル「うねり」の値（/はなし）",
                "ルーパー": "ラベル「ルーパー」の値",
                "ビニール前": "ラベル「ビニール前」の値",
                "エンド処理": "仕掛 または 済（記載なければ仕掛）",
                "板": "下部OK判定欄の記号（〇=フラット、△=許容範囲、×=要調整）"
              }}
            ]
            """
            response = client.models.generate_content(
                model='gemini-3.5-flash-lite',
                contents=(prompt, image),
                config=types.GenerateContentConfig(response_mime_type="application/json")
            )
            rows_data = json.loads(response.text)
            if not rows_data:
                st.warning(f"「{target_date_str}」のデータが見つかりませんでした。")
                st.session_state.extracted_df = None
            else:
                df_temp = pd.DataFrame(rows_data)
                if "コイル番号" in df_temp.columns:
                    df_temp["コイル番号"] = df_temp["コイル番号"].apply(clean_coil_no)
                st.session_state.extracted_df = df_temp

# --- 4. スマホ画面での確認・修正＆転記確定 ---
if st.session_state.extracted_df is not None:
    df = st.session_state.extracted_df
    st.subheader(f"② 読み取り確認（計 {len(df)} 行）")

    # 商社とメーカーのドロップダウン一括選択
    col1, col2 = st.columns(2)
    with col1:
        detected_shosha = str(df.loc[0, "商社"]).strip() if "商社" in df.columns else ""
        shosha_options = SHOSHA_LIST + ["その他（表で手入力）"]
        default_s_idx = shosha_options.index(detected_shosha) if detected_shosha in SHOSHA_LIST else len(SHOSHA_LIST)
        selected_shosha = st.selectbox("🏢 商社（全行一括）", shosha_options, index=default_s_idx)

    with col2:
        detected_maker = str(df.loc[0, "メーカー"]).strip() if "メーカー" in df.columns else ""
        maker_options = MAKER_LIST + ["その他（表で手入力）"]
        default_m_idx = maker_options.index(detected_maker) if detected_maker in MAKER_LIST else len(MAKER_LIST)
        selected_maker = st.selectbox("🏭 メーカー（全行一括）", maker_options, index=default_m_idx)

    if selected_shosha != "その他（表で手入力）":
        df["商社"] = selected_shosha
    if selected_maker != "その他（表で手入力）":
        df["メーカー"] = selected_maker

    edited_df = st.data_editor(df, num_rows="dynamic")

    if st.button("③ スプレッドシートの下段に新規転記", type="primary", use_container_width=True):
        with st.spinner("2ページ目の棚番一覧を照合して転記中..."):
            ss = get_spreadsheet()
            sheet1 = ss.get_worksheet(0)
            tana_master = load_tana_master_from_sheet2(ss)

            records = edited_df.fillna("").to_dict(orient="records")
            existing_col_b = sheet1.col_values(2)
            next_row = len(existing_col_b) + 1

            for r in records:
                coil_no = clean_coil_no(r.get("コイル番号", ""))
                last3 = coil_no[-3:] if len(coil_no) >= 3 else coil_no
                steel = str(r.get("鋼種", "")).strip()
                finish = str(r.get("仕上", "")).strip()
                thick = normalize_thick(r.get("板厚", ""))
                width = str(r.get("幅", "1000")).strip() or "1000"

                # 2ページ目の棚番一覧から自動補完
                tana = tana_master.get((steel, finish, thick, width), "")

                # 寄り欄が日付に変換されるのを防ぐため文字列として明示
                yori_val = str(r.get("寄り", "")).strip()
                if yori_val and re.match(r"^\d+[-/]\d+$", yori_val):
                    yori_val = "'" + yori_val

                row_33 = [
                    last3, steel, finish, thick, width,
                    r.get("商社", ""), coil_no, tana, r.get("メーカー", ""),
                    sheet_date_str, r.get("端材", ""), r.get("回数", ""),
                    r.get("圧下1", ""), r.get("圧下2", ""), r.get("圧下3", ""),
                    r.get("圧下4", ""), r.get("圧下5", ""),
                    r.get("傾斜値_出側", ""), r.get("傾斜値_入側", ""),
                    r.get("耳波1番", ""), r.get("耳波5番", ""), r.get("膨らみ", ""),
                    r.get("反り", ""), yori_val, r.get("カット断面", ""),
                    r.get("U字", ""), r.get("レベラー前断面", ""), r.get("うねり", ""),
                    r.get("ルーパー", ""), r.get("ビニール前", ""),
                    r.get("エンド処理", "仕掛"), 0, r.get("板", "")
                ]
                sheet1.update(f"A{next_row}:AG{next_row}", [row_33], value_input_option="USER_ENTERED")
                next_row += 1

            st.balloons()
            st.success(f"{len(records)}行を棚番自動補完付きで転記しました！")
            st.session_state.extracted_df = None
