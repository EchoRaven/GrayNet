use std::{convert::Infallible, env, net::SocketAddr};

use bytes::Bytes;
use http_body_util::Full;
use hyper::{body::Incoming, server::conn::http1, service::service_fn, Request, Response};
use hyper_util::rt::TokioIo;
use socket2::SockRef;
use tokio::net::TcpListener;

async fn response(request: Request<Incoming>) -> Result<Response<Full<Bytes>>, Infallible> {
    let length = request
        .uri()
        .path()
        .strip_prefix('/')
        .and_then(|value| value.parse::<usize>().ok())
        .filter(|length| *length <= 32 * 1024 * 1024)
        .unwrap_or(1024);
    Ok(Response::builder()
        .header("Content-Length", length)
        .header("Connection", "close")
        .body(Full::new(Bytes::from(vec![b'a'; length])))
        .unwrap())
}

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error + Send + Sync>> {
    let address: SocketAddr = env::args()
        .nth(1)
        .unwrap_or_else(|| "0.0.0.0:8094".into())
        .parse()?;
    let listener = TcpListener::bind(address).await?;
    eprintln!("listening at {address}");
    loop {
        let (socket, _) = listener.accept().await?;
        socket.set_nodelay(true)?;
        SockRef::from(&socket).set_send_buffer_size(8192)?;
        tokio::spawn(async move {
            if let Err(error) = http1::Builder::new()
                .keep_alive(false)
                .writev(false)
                .serve_connection(TokioIo::new(socket), service_fn(response))
                .await
            {
                eprintln!("connection error: {error}");
            }
        });
    }
}
