# 家園精選伺服器：內容設定

安裝了「家園精選伺服器」的電腦，每 30 分鐘會從這裡讀取 `featured.json` 和 `images/`。

- 改名稱、公告（motd）、簡介：直接改 `featured.json`。
- 換圖片：**用新的檔名**上傳到 `images/`，再改 `featured.json` 裡的檔名（同檔名不會重新下載）。
- 圖片只接受 `images/英數檔名.png|jpg`，單張 8 MB 以內。
## code/（程式更新，請勿手動修改）

由 `tools\publish-update.ps1` 產生並簽章。安裝的電腦每天檢查一次，**簽章驗證通過**才會套用；手動改這裡的檔案只會讓驗證失敗、被拒絕。
