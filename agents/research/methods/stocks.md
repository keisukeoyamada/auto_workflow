# 株・銘柄を調べる
- 使うとき: 株価・決算日・配当・バリュエーション（PER/PBR/配当利回り）・ニュースの確認（株リサーチ kabu からの依頼が多い）
- 見る順: 会社の IR（決算短信・決算説明資料）→ 日本株は TDnet・EDINET、米国株は SEC EDGAR（10-K/10-Q/8-K）→ 取引所・大手金融メディア → アナリスト評価はメディアの集計を出典付きで
- 返す形: 銘柄名（コード/ティッカー）・項目・値・時点（いつの株価／何期の決算か）・出典 URL・確認日
- 注意: 株価・利回りは時点でぶれるので必ず時点を書く。予想値（会社予想・コンセンサス）と実績値を混ぜない。SNS・匿名ブログの断言は根拠にしない
- 株価の数字: 検索結果の記事より、Yahoo Finance の chart API（キー不要・非公式）が確実。`https://query1.finance.yahoo.com/v8/finance/chart/<コード>?range=5d&interval=1d`（日本株は `7203.T`、米国株は `NVDA`、`BRK-B`）。`meta.regularMarketPrice` が直近の値、`regularMarketTime` がその時刻（UNIX 秒）。取れなければ株探（kabutan.jp/stock/?code=7203）や Yahoo!ファイナンスのページ
