use std::time::Duration;

use courier_registry::{RegistryClient, RegistryInvitationPurpose, RegistrySession};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::{TcpListener, TcpStream},
    time::timeout,
};
use url::Url;

const CALLBACK: &str = "http://127.0.0.1:47822";
const RESPONSE: &[u8] = b"HTTP/1.1 200 OK\r\nContent-Type: text/plain; charset=utf-8\r\nCache-Control: no-store\r\nConnection: close\r\n\r\nReturn to Courier to finish signing in. You can close this tab.";

pub async fn login(
    client: &RegistryClient,
    purpose: RegistryInvitationPurpose,
    managed: bool,
) -> Result<RegistrySession, String> {
    let listener = TcpListener::bind(("127.0.0.1", 47822)).await.map_err(|_| {
        "Could not open the Courier sign-in port. Close other sign-in windows and retry."
            .to_string()
    })?;
    let start = client
        .start_sso(purpose)
        .await
        .map_err(|error| error.to_string())?;
    let url = Url::parse(&start.authorization_url)
        .map_err(|_| "Invalid Icy Seas sign-in URL".to_string())?;
    if url.scheme() != "https"
        || url.host_str().is_none()
        || (managed
            && (url.origin().ascii_serialization() != "https://id.icyseascolab.io"
                || url.path() != "/realms/icyseas/protocol/openid-connect/auth"))
        || !url.username().is_empty()
        || url.password().is_some()
    {
        return Err("Invalid Icy Seas sign-in URL".into());
    }
    open::that_detached(url.as_str())
        .map_err(|_| "Could not open the system browser".to_string())?;
    let code = timeout(
        Duration::from_secs(300),
        receive_callback(listener, &start.state),
    )
    .await
    .map_err(|_| "Icy Seas sign-in timed out".to_string())??;
    client
        .finish_sso(&start.handle, &code)
        .await
        .map_err(|error| error.to_string())
}

async fn receive_callback(listener: TcpListener, state: &str) -> Result<String, String> {
    loop {
        let (mut stream, _) = listener
            .accept()
            .await
            .map_err(|_| "Sign-in listener failed")?;
        if let Ok(Some(response)) =
            timeout(Duration::from_secs(2), read_callback(&mut stream, state)).await
        {
            let _ = timeout(Duration::from_secs(2), stream.write_all(RESPONSE)).await;
            return response;
        }
    }
}

async fn read_callback(stream: &mut TcpStream, state: &str) -> Option<Result<String, String>> {
    let mut bytes = Vec::new();
    let mut chunk = [0; 512];
    while bytes.len() < 8192 {
        let count = stream.read(&mut chunk).await.ok()?;
        if count == 0 {
            return None;
        }
        bytes.extend_from_slice(&chunk[..count]);
        if let Some(end) = bytes.windows(2).position(|value| value == b"\r\n") {
            return parse_request(std::str::from_utf8(&bytes[..end]).ok()?, state);
        }
    }
    None
}

fn parse_request(line: &str, expected_state: &str) -> Option<Result<String, String>> {
    let mut words = line.split_ascii_whitespace();
    if words.next()? != "GET" {
        return None;
    }
    let target = words.next()?.strip_prefix("/callback?")?;
    let url = Url::parse(&format!("{CALLBACK}/callback?{target}")).ok()?;
    let pairs: Vec<_> = url.query_pairs().collect();
    let one = |name: &str| {
        let mut matches = pairs.iter().filter(|(key, _)| key == name);
        let first = matches.next()?;
        matches.next().is_none().then(|| first.1.as_ref())
    };
    if one("state")? != expected_state {
        return None;
    }
    if one("error").is_some() {
        return Some(Err("Icy Seas sign-in was declined or canceled".to_string()));
    }
    let code = one("code")?;
    (!code.is_empty()).then(|| Ok(code.to_string()))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_accepts_the_registered_callback_and_exact_state() {
        assert_eq!(
            parse_request("GET /callback?state=abc&code=a%2Bb HTTP/1.1", "abc"),
            Some(Ok("a+b".into()))
        );
        assert!(parse_request("GET /callback?state=no&code=a HTTP/1.1", "abc").is_none());
        assert!(parse_request("GET /other?state=abc&code=a HTTP/1.1", "abc").is_none());
        assert!(
            parse_request("GET /callback?state=abc&state=xyz&code=a HTTP/1.1", "abc").is_none()
        );
        assert!(
            parse_request(
                "GET /callback?state=abc&error=access_denied HTTP/1.1",
                "abc"
            )
            .unwrap()
            .is_err()
        );
    }
}
