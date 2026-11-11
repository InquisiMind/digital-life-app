// ws 握手探针：复现/定位 tokio-tungstenite 对云端 ws 的握手问题
use futures_util::{SinkExt, StreamExt};

#[tokio::main]
async fn main() {
    let url = std::env::args().nth(1).expect("usage: ws_probe <url>");
    println!("probe -> {url}");
    let req = http::Request::builder()
        .method("GET")
        .uri(&url)
        .header("Host", url.split("//").nth(1).unwrap_or("").split("/").next().unwrap_or(""))
        .header("Connection", "Upgrade")
        .header("Upgrade", "websocket")
        .header("Sec-WebSocket-Version", "13")
        .header("Sec-WebSocket-Key", tokio_tungstenite::tungstenite::handshake::client::generate_key())
        .header("X-Access-Code", "A5D187DB")
        .body(())
        .unwrap();
    match tokio_tungstenite::connect_async(req).await {
        Ok((mut ws, resp)) => {
            println!("CONNECTED. status={}", resp.status());
            // 发一段假 PCM 帧看回应
            let pcm = vec![0u8; 1280];
            use tokio_tungstenite::tungstenite::Message;
            let _ = ws.send(Message::Binary(pcm)).await;
            match tokio::time::timeout(std::time::Duration::from_secs(5), ws.next()).await {
                Ok(Some(Ok(m))) => println!("recv: {} bytes / text={:?}", m.len(), m.into_text().ok()),
                Ok(Some(Err(e))) => println!("recv err: {e}"),
                Ok(None) => println!("stream ended"),
                Err(_) => println!("timeout waiting"),
            }
        }
        Err(e) => println!("FAILED: {e}"),
    }
}
