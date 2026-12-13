import streamlit as st
from google import genai
from google.genai import types
from PIL import Image
import json
import datetime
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

def get_sheet():
    scopes = ["".join(["https://www.", "googleapis", ".com/auth/spreadsheets"])]
    creds_dict = dict(st.secrets["gcp_service_account"])
    creds_dict["private_key"] = creds_dict["private_key"].replace("\\n", "\n")
    creds = Credentials.from_service_account_info(creds_dict, scopes=scopes)
    gc = gspread.authorize(creds)
    return gc.open_by_key(SPREADSHEET_ID).get_worksheet(0)

# 棚番マスター（自動補完用）
TANA_MASTER = {
    ("430", "№4", "0.8", "1000"): "J905", ("430", "№4", "1", "1000"): "J914",
    ("430", "№4", "1.2", "1000"): "J917", ("430", "№4", "1.5", "1000"): "J919",
    ("430", "№4", "2", "1000"): "J921", ("430D", "№4", "0.9", "1000"): "J932",
    ("430", "2B", "0.6", "1000"): "J950", ("430", "2B", "0.8", "1000"): "J951",
    ("430", "2B", "1", "1000"): "J953", ("430", "2B", "1.2", "1000"): "J955",
    ("430", "2B", "1.5", "1000"): "J957", ("430", "2B", "2", "1000"): "J959",
    ("430", "HL", "0.8", "1000"): "J970", ("430", "MD", "0.8", "1000"): "J990",
    ("430", "MD", "1", "1000"): "J992", ("430", "MD", "1.2", "1000"): "J994",
    ("430", "MD", "1.5", "1000"): "J996", ("430", "MD", "2", "1000"): "J998",
    ("304", "№4", "0.8", "1000"): "K903", ("304", "№4", "1", "1000"): "K907",
    ("304", "№4", "1.2", "1000"): "K911", ("304", "№4", "1.5", "1000"): "K917",
    ("304", "№4", "2", "1000"): "K919", ("304", "2B", "1", "1000"): "K928",
    ("304", "2B", "1.2", "1000"): "K930", ("304", "2B", "1.5", "1000"): "K933",
    ("304", "2B", "2", "1000"): "K937", ("304", "BA", "1", "1000"): "K953",
    ("304", "BA", "1.2", "1000"): "K955", ("304", "BA", "1.5", "1000"): "K960",
    ("304", "BA", "2", "1000"): "K964", ("304", "#400", "1.2", "1000"): "K971",
    ("316", "2B", "1.2", "1000"): "K983", ("316", "2B", "1", "1000"): "K985",
}

# --- 3. スマホ操作UI（カレンダー1つに統合） ---
selected_date = st.date_input("記録日を選択（カレンダー）", value=datetime.date.today())

# 記録表検索用の日付（例: 12/11 ※ゼロ埋めなし）と、シート記録用の日付（例: 2026/12/11）を自動生成
target_date_str = f"{selected_date.month}/{selected_date.day}"
sheet_date_str = selected_date.strftime("%Y/%m/%d")

st.caption(f"🔍 記録表から「{target_date_str}」を抽出し、シートに「{sheet_date_str}」として転記します")

uploaded_file = st.file_uploader("記録表を写メる・選ぶ", type=["jpg", "jpeg", "png"])

if "extracted_df" not in st.session_state:
    st.session_state.extracted_df = None

if uploaded_file:
    image = Image.open(uploaded_file)
    st.image(image, caption="送信画像", use_container_width=True)

    if st.button(f"① 写メから「{target_date_str}」のデータを読み取る", type="primary", use_container_width=True):
        with st.spinner("手書き数値と症状を解析中..."):
            prompt = f"""
            この手書きの「圧下・歪み記録表」から、記録日が「{target_date_str}」の列（または行）データのみをすべて抽出してください。
            紙の上部にある共通情報（鋼種、仕上、板厚、幅、商社、コイル番号、メーカー、傾斜値など）も全データに引き継いでください。
            手書きの「.2」は「0.2」、「-.3」は「-0.3」のように正確な数値表記に直してください。マイナス符号（-）の見落としに細心の注意を払ってください。
            仕上げの「No4」や「No.4」は「№4」に統一してください。
            斜線「/」のみの項目は「なし」としてください。
            出力は以下のJSONリスト形式のみにしてください。

            [
              {{
                "鋼種": "304や430など",
                "仕上": "2B, №4, MD, BAなど",
                "板厚": "1.5など",
                "幅": "記載なければ1000",
                "商社": "山伸, 阪和, NS, ナスなど",
                "コイル番号": "記載通り",
                "メーカー": "記載通り",
                "端材": "記載あれば数値、なければ空文字",
                "回数": "1回, 2, 3など",
                "圧下1": "1番の数値",
                "圧下2": "2番の数値",
                "圧下3": "3番の数値",
                "圧下4": "4番の数値",
                "圧下5": "5番の数値",
                "傾斜値_出側": "記載あれば数値、なければ空文字",
                "傾斜値_入側": "記載あれば数値、なければ空文字",
                "耳波1番": "なし, 大, 浮きなど",
                "耳波5番": "なし, 大など",
                "膨らみ": "なし, 両面, 表, 裏など",
                "反り": "なし, 上反り, 下反りなど",
                "寄り": "なし, 5番側, 1番側, 5番1ミリなど",
                "カット断面": "真っすぐ, 山, 谷など",
                "U字": "なし, U字, 逆U字など",
                "レベラー前断面": "山小, 谷など",
                "うねり": "なし, ありなど",
                "ルーパー": "フラット, 1番耳波など",
                "ビニール前": "弛み小, 小刻み耳波など",
                "エンド処理": "仕掛 または 済（記載なければ仕掛）",
                "板": "OK判定（〇=フラット、△=許容範囲、×=要調整）"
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
                st.session_state.extracted_df = pd.DataFrame(rows_data)

# --- 4. スマホ画面での確認・修正＆転記確定 ---
if st.session_state.extracted_df is not None:
    st.subheader("② 読み取り確認（タップで数値修正可）")
    edited_df = st.data_editor(st.session_state.extracted_df, num_rows="dynamic")

    if st.button("③ スプレッドシートに転記確定", type="primary", use_container_width=True):
        with st.spinner("シートへ書き込み中..."):
            sheet = get_sheet()
            records = edited_df.fillna("").to_dict(orient="records")
            for r in records:
                coil_no = str(r.get("コイル番号", "")).strip()
                last3 = coil_no[-3:] if len(coil_no) >= 3 else coil_no
                steel = str(r.get("鋼種", "")).strip()
                finish = str(r.get("仕上", "")).strip()
                thick = str(r.get("板厚", "")).strip()
                width = str(r.get("幅", "1000")).strip() or "1000"
                tana = TANA_MASTER.get((steel, finish, thick, width), "")

                row_34 = [
                    "", last3, steel, finish, thick, width,
                    r.get("商社", ""), coil_no, tana, r.get("メーカー", ""),
                    sheet_date_str, r.get("端材", ""), r.get("回数", ""),
                    r.get("圧下1", ""), r.get("圧下2", ""), r.get("圧下3", ""),
                    r.get("圧下4", ""), r.get("圧下5", ""),
                    r.get("傾斜値_出側", ""), r.get("傾斜値_入側", ""),
                    r.get("耳波1番", ""), r.get("耳波5番", ""), r.get("膨らみ", ""),
                    r.get("反り", ""), r.get("寄り", ""), r.get("カット断面", ""),
                    r.get("U字", ""), r.get("レベラー前断面", ""), r.get("うねり", ""),
                    r.get("ルーパー", ""), r.get("ビニール前", ""),
                    r.get("エンド処理", "仕掛"), 0, r.get("板", "")
                ]
                sheet.append_row(row_34, value_input_option="USER_ENTERED")

            st.balloons()
            st.success(f"{len(records)}件のデータを転記しました！")
            st.session_state.extracted_df = None
