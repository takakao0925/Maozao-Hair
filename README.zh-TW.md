# Maozao Hair Strand Tool（貓藻髮絲工具）

[English](README.md) | **繁體中文**

Blender 外掛：仿 VRoid 的做法，先建立一個 **Hairnet（髮網）** 決定頭髮的弧度與體積，再直接在髮網上畫出一條條髮絲（髮片），並調整寬度、形狀與厚度，最後拆成獨立的物件。

- 作者：Taka
- 版本：0.28.1
- 需求：Blender 4.2 以上（以 Blender 5.2 開發測試）
- 授權：見 [LICENSE](LICENSE)（可免費使用，包含商業用途；不可修改、不可販售本工具）

## 安裝

1. 下載本儲存庫，把 `src/maozao_hair` 資料夾壓縮成 `maozao_hair.zip`（zip 裡要直接看到 `blender_manifest.toml`）。
2. Blender → Edit → Preferences → Get Extensions → 右上角下拉選單 → **Install from Disk…**，選剛剛的 zip。
3. 在 Installed 清單中確認已啟用。
4. 在 3D 視窗按 **N**，找到分頁 **Maozao Hair**。

更新版本時，請先存檔並完整重新啟動 Blender。

## 使用流程

同一時間只會展開一個步驟：點某個步驟的標題就會展開它，前一個自動收合。

最上面是永遠顯示的 **Smooth** 面板（開關與 Smoothness，以及手動調整過的髮絲是否一起平滑），在髮絲變成物件之前，對全部髮絲都有效。

| 步驟 | 做什麼 |
|---|---|
| Step 1: Hairnet | 新增或指定髮網（鳥籠狀網格），可在 Edit Mode 調整形狀。每個髮網各自擁有一份髮片 |
| Step 2: Width | 設定髮片寬度：手動輸入或在髮網邊緣上取樣；用曲線決定沿髮絲的寬度變化，內建 Default、Straight Hair、Flat、Droplet、Spindle、Pointed Tip 預設 |
| Step 3: Draw Centerline | 在髮網上畫中心線，自動長出貼合髮網的髮片；可設定每條髮絲的列數與寬度點數、變化量、平滑度 |
| Step 4: Adjust Shape（選用） | 像 Edit Mode 一樣點選、Shift 加選、框選，移動中心線或個別頂點；可逐條調整寬度與曲線 |
| Step 5: Thickness | 全部髮絲的厚度、邊緣厚度、斷面形狀、髮尾變薄 |
| Step 6: Adjust Thickness（選用） | 針對單一髮絲覆寫厚度設定 |
| Step 7: Apply Thickness | **Apply Thickness** 讓厚度生效（Solidify 修改器 + 頂點群組），**Remove** 移除，**Bake** 烘焙成固定網格 |
| Step 8: Object | **Create as Group** 挑選幾條髮絲合成一個物件，**Create as One** 把全部變成一個物件，**Separate All** 每條髮絲各自一個物件。建立前會跳出確認視窗，因為無法復原 |

厚度是用 Solidify 修改器加頂點群組做的，Step 5、6 只是先存設定，要到 Step 7 按 **Apply Thickness** 才會生效。

## 小提醒

- 按鈕變成**藍色**代表這個工具或編輯狀態正在進行中，再按一次同一顆按鈕就會結束（也可以按 Esc 或右鍵）。
- 繪製、調整等工具是互動式的：按 Esc、Enter 或右鍵結束；Alt、中鍵、滾輪照常轉視角。
- 用 Create as Group / One / Separate All 做出來的物件就是一般的網格，即使來自同一個髮網，也**永遠不能**再用前面任何步驟（Step 1～7）編輯；請先調整好再建立。
- 髮片只有 3 個寬度點時，不同斷面形狀看起來會一樣，可用 Add Width Points 增加。

## 回報問題

請到本儲存庫的 Issues 頁面，附上 Blender 版本與重現步驟。
