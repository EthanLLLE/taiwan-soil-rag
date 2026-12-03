# 臺灣農田表土資料的 MaiAgent 匯入與查詢

## 知識庫試跑

1. 在 MaiAgent 建立測試知識庫，將 `soil-output/pilot.jsonl` 和 `soil-output/土壤資料字典.md` 上傳到「文件」，選 **MaiAgent Parser**，等兩個檔案完成解析。預設解析器的支援格式見 [MaiAgent Parser 文件](https://docs.maiagent.ai/tech/quickstart/parser)。
2. 用下列問題測試「AI 搜尋」，確認同一筆網格的 ID、測值和引用可以一起找到，再掛到 Agent。JSONL 內的 `metadata` 是資料內容。MaiAgent 的知識庫篩選設定依帳號配置，請在後台驗證需要使用的文件標籤或 metadata。
3. 若要測試全量文件檢索，另建知識庫並上傳 `soil-output/jsonl/` 下的 23 個 JSONL 及資料字典。先確認方案的上傳額度及索引成本。試跑 JSONL 與全量資料重疊，請各自用於不同的知識庫。
4. 啟用空間工具後，建議常駐知識庫放資料字典，點位數字與區域統計由工具供應。

| 驗收問題 | 預期結果 |
| --- | --- |
| `soil_3826_307579.1085_2798544.3664` 的水法 pH？ | 新北市石門區網格，`pH_H2O = 4.72`，附來源與網格 ID |
| 緯度 25.295840655、經度 121.573041095 的水法 pH？ | 呼叫點位工具並回傳同一網格及數值 |
| 比較新北市石門區和三芝區的平均水法 pH | 分別呼叫區域工具，列出兩區平均值及有效筆數，以回傳值比較 |
| 同一網格的 M3 磷是零嗎？ | 原始碼是零，含義未確認，回答為無可用測值 |
| 這格每公頃要施多少肥？ | 說明網格資料的限制及現地採樣需求 |

可貼到 Agent 的角色指令：

> 地點或座標查詢使用 query_soil_at_location，區域比較使用 query_soil_in_area。地址有多個候選時請使用者選擇或提供座標。點位在邊界時請列出所有命中網格。沒有資料覆蓋時直接說明。只將 measurements 中的非空值當成可引用測值，zero_unverified 與 missing 回覆為無可用測值。點位回答附網格 ID、行政區（如有）、中心經緯度及資料來源，區域比較附行政區或範圍、有效筆數、指標方法與資料來源。不得由網格資料開立定量施肥處方。若只開啟知識庫，請以可核對的網格 ID 解讀樣本或回答資料字典問題。需要精確定位或彙總時，請說明須啟用查詢工具。

## 啟動空間服務

本機 Python 3.12 環境可直接執行以下指令：

```powershell
.\.venv\Scripts\python.exe -m uvicorn soil_api:app --host 127.0.0.1 --port 8000
```

| 介面 | 位址 |
| --- | --- |
| OpenAPI 測試頁 | `http://127.0.0.1:8000/docs` |
| 精確查點 | `POST /soil/location` |
| 區域統計 | `POST /soil/area` |
| MCP Streamable HTTP | `http://127.0.0.1:8000/tools/mcp` |

點位以原始 TWD97 網格四至查詢，邊界共同涵蓋時回傳所有網格。區域統計按網格中心納入，每格權重相同，分位數採 inclusive 線性插值。若同時傳入行政區與 bbox，兩項都要符合。只提供縣市或鄉鎮作為地點時，請用區域工具。

服務預設使用 `soil-output/soil.sqlite`，可用 `SOIL_DB` 指定其他路徑。地址及地標需設定可信任、Nominatim Search 相容的 `SOIL_GEOCODER_URL`（完整搜尋端點，回傳 JSONv2），可加 `SOIL_GEOCODER_USER_AGENT`。地址查詢會送至配置的服務，先依資料使用條件選定服務。未配置時，Agent 可請使用者提供座標。

MaiAgent SaaS 接入時，在可供 MaiAgent 存取的主機執行服務，使用具存取控管的 HTTPS 反向代理，讓代理保留 Host，並設定 `SOIL_MCP_HOST` 為該網域。把 `https://你的網域/tools/mcp` 加入 MaiAgent 的工具頁，再連到 Agent。此專案的 API 和 MCP 本身未包含帳號登入，由部署端處理存取控管。接入方式見 [MaiAgent MCP 教學](https://cookbook.maiagent.ai/scenarios/mcp)。

## 重建與本機驗收

```powershell
uv venv --python 3.12
uv pip install -r requirements.txt
.\.venv\Scripts\python.exe build_soil.py --out soil-output-v2
.\.venv\Scripts\python.exe -m unittest -v test_soil
```

從[農業部資料集](https://data.gov.tw/dataset/112848)下載 TWD97 版土壤 Shapefile，將解壓後的五個同名圖資檔放到專案根目錄。從[國土測繪中心下載頁](https://maps.nlsc.gov.tw/pro/download.jsp)下載鄉鎮市區界線（TWD97 經緯度），將 ZIP 存成 `nlsc-townships.zip`。也可用 `--soil`、`--townships` 指定其他位置。本次使用行政區主圖層 `TOWN_MOI_1120317`。`manifest.json` 留存圖層名稱、來源校驗碼、各欄位的資料狀態計數與分檔大小。驗收測試預設讀取 `soil-output` 和原始 Shapefile。
