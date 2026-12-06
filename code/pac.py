"""在代理本身的 http://127.0.0.1:<port>/proxy.pac 提供 PAC 檔。

PAC 只把精選伺服器需要的幾個網域導到本機代理，其他所有連線（瀏覽器、其他程式）都直接連線。
代理沒開的時候，"; DIRECT" 讓這些網域也會直接連線，遊戲照常運作（只是顯示原本的精選）。
"""
from mitmproxy import ctx, http

# 跟 start 腳本的 --allow-hosts 保持一致
HOST_REGEX_JS = r"/^(gatherings[\w-]*\.franchise|layout\.mktpl|cdn\.gatherings\.franchise)\.minecraft-services\.net$/i"


def _pac():
    port = ctx.options.listen_port or 8080
    return (
        "function FindProxyForURL(url, host) {\n"
        f"  if ({HOST_REGEX_JS}.test(host)) return \"PROXY 127.0.0.1:{port}; DIRECT\";\n"
        "  return \"DIRECT\";\n"
        "}\n"
    ).encode()


def request(flow: http.HTTPFlow):
    # 直接打到代理本身（不是經由代理轉送）的 /proxy.pac 請求
    if flow.request.path.split("?")[0] == "/proxy.pac" and flow.request.host in ("127.0.0.1", "localhost") \
            and flow.request.port == (ctx.options.listen_port or 8080):
        flow.response = http.Response.make(200, _pac(), {"Content-Type": "application/x-ns-proxy-autoconfig",
                                                         "Cache-Control": "no-cache"})

# 1.0.9：自動更新流程測試（無功能變更）
