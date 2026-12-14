# Courier Desktop releases

Courier Desktop release artifacts are built on native GitHub-hosted runners when a GitHub Release is published, then attached to that existing release. Mac artifacts are signed and notarized during the build.

The workflow produces:

- a signed and notarized DMG for Apple Silicon Macs;
- a signed and notarized DMG for Intel Macs;
- an Authenticode-signed Windows x64 NSIS installer;
- a Windows x64 portable ZIP containing the Authenticode-signed standalone executable and a short README;
- a Linux x64 AppImage.

Windows release builds use SSL.com eSigner through CodeSignTool.
The workflow verifies the publisher and timestamp on both the executable and
installer before packaging and running the launch smoke tests. The Windows
release job fails before uploading if signing setup or verification fails.

### Portable Windows ZIP

Extract `Icy-Seas-Courier_<version>_windows-x64-portable.zip` and run
`courier-desktop.exe`. It does not install the app or the Microsoft Edge
WebView2 Runtime. WebView2 must already be installed on the Windows x64
computer; if it is missing, install Microsoft's
[Evergreen WebView2 Runtime](https://developer.microsoft.com/microsoft-edge/webview2/).
The NSIS installer checks for WebView2 and downloads its bootstrapper when
needed. The ZIP is useful where installation is restricted or an unpacked
copy is preferred. If Windows reports a missing `VCRUNTIME` or `MSVCP` DLL,
install the current [Microsoft Visual C++ x64 Redistributable](https://learn.microsoft.com/en-us/cpp/windows/latest-supported-vc-redist).

Portable refers to the application files, not its data. Courier keeps its
SQLite transfer state in the current Windows user's local app-data directory
and Registry credentials in that user's Windows Credential Manager. The ZIP
and NSIS installer share those per-user records. Removing the extracted folder
does not remove saved transfers or credentials; moving the ZIP to another
computer or Windows account does not carry them along.

## Apple account prerequisites

Direct distribution outside the Mac App Store requires a paid Apple Developer Program membership. The Apple Developer Account Holder must create the `Developer ID Application` certificate.

1. On a trusted Mac, create a certificate signing request in Keychain Access.
2. In Apple Developer Certificates, Identifiers & Profiles, create a **Developer ID Application** certificate from that request.
3. Install the downloaded certificate on the Mac. In Keychain Access, confirm that it appears under **My Certificates** with its private key nested beneath it.
4. Export the certificate and private key as a password-protected `.p12` file.
5. In App Store Connect, open **Users and Access → Integrations** and create an API key with Developer access. Record its issuer ID and key ID, then download the `.p8` private key. Apple permits the private-key download only once.

The application identifier is `co.icyseas.courier`. The current workflow distributes the app directly and does not submit it to the Mac App Store.

### Local Mac signing

Local certificate material may be staged under the repository's ignored
`.signing/apple/` directory and imported into the login keychain. Courier's local
build helper selects a `Developer ID Application` identity when available and
otherwise accepts an `Apple Development` identity with an explicit warning:

```bash
cd apps/courier-desktop
npm run tauri:build:mac-local
```

The helper intentionally fails before compiling when `security find-identity -v
-p codesigning` reports no usable identity. A downloaded `.cer` contains only the
public certificate; it becomes a signing identity only when Keychain also has its
matching private key. Export that certificate and private key from the Mac that
created the CSR as a password-protected `.p12`, or revoke/reissue it from a CSR
created on the build Mac.

An `Apple Development` signature is for local testing only. It does not replace
the `Developer ID Application` identity and App Store Connect API key required by
the release workflow for external distribution and notarization.

### Local notarized DMG

The dedicated local release command requires a `Developer ID Application`
identity in the login keychain. It will not fall back to an Apple Development
identity. Store the App Store Connect `.p8` file as the ignored
`.signing/apple/AuthKey_<key-id>.p8` and store the issuer ID in the ignored
`.signing/apple/notarization.env` file. The command derives the key ID from the
filename when it is the only such key in that directory:

```bash
cd apps/courier-desktop
npm run tauri:build:mac-notarized
```

Set `APPLE_API_ISSUER` in the shell to override the saved value. Set
`APPLE_API_KEY_PATH` instead when the `.p8` file is stored elsewhere. The key ID
must also be supplied as `APPLE_API_KEY` when more than one local `.p8` file is
present.

The command submits the application to Apple through Tauri, waits for the result,
and then validates the strict signature, Gatekeeper assessment, and stapled
notarization ticket before succeeding. The DMG is written under
`apps/courier-desktop/src-tauri/target/release/bundle/dmg/`.

## Enroll the Windows certificate in SSL.com eSigner

1. Open the validated code-signing order in SSL.com. Under **eSigner Cloud
   Signing Enrollment**, choose **OTP APP**, set the PIN, and click **Create OTP
   and issue certificate**. [SSL.com eSigner enrollment guide](https://www.ssl.com/how-to/enroll-esigner-remote-document-ev-code-signing/)
2. Save the automation TOTP secret for that enrollment in your credential
   manager for GitHub Actions. [SSL.com automation guide](https://www.ssl.com/how-to/automate-esigner-ev-code-signing/)

## Configure GitHub secrets

Create a GitHub Actions environment named `desktop-release`, add a required reviewer, and store these as environment secrets:

| Secret | Value |
| --- | --- |
| `APPLE_CERTIFICATE` | Base64-encoded Developer ID `.p12` file |
| `APPLE_CERTIFICATE_PASSWORD` | Password assigned while exporting the `.p12` file |
| `APPLE_API_ISSUER` | App Store Connect API issuer ID |
| `APPLE_API_KEY` | App Store Connect API key ID |
| `APPLE_API_PRIVATE_KEY` | Base64-encoded App Store Connect `.p8` private key |
| `ESIGNER_USERNAME` | SSL.com eSigner account username |
| `ESIGNER_PASSWORD` | SSL.com eSigner account password |
| `ESIGNER_TOTP_SECRET` | SSL.com eSigner automation TOTP secret |

Encode the files without line wrapping:

```bash
openssl base64 -A -in DeveloperIDApplication.p12 -out DeveloperIDApplication.p12.base64
openssl base64 -A -in AuthKey_KEYID.p8 -out AuthKey_KEYID.p8.base64
```

Copy each encoded file's contents into its corresponding GitHub secret. Never commit the `.p12`, `.p8`, their base64 encodings, or their passwords. Retain the source credentials in the organization's approved credential store; GitHub Secrets are a CI delivery mechanism, not the authoritative backup.

Restrict creation of tags matching `courier-v*` with a repository ruleset. With a required reviewer configured for `desktop-release`, GitHub requests approval before releasing signing credentials to a job.

The workflow creates a temporary keychain on each macOS runner, imports the Developer ID identity, signs the application, submits it to Apple for notarization, staples the notarization ticket, and deletes the temporary keychain after the build.

For Windows, set the `ESIGNER_MODE` configuration variable to `PROD` in the
same environment. Set or replace the three `ESIGNER_*` secrets together if the
existing values belong to an earlier enrollment. You can enter each value at
the GitHub CLI prompt:

```sh
gh secret set ESIGNER_USERNAME --env desktop-release
gh secret set ESIGNER_PASSWORD --env desktop-release
gh secret set ESIGNER_TOTP_SECRET --env desktop-release
```

The Windows workflow expects the publisher `Icy Seas Co-Laboratory`. To verify
against a specific certificate as well, set the optional environment variable
`COURIER_WINDOWS_CERTIFICATE_THUMBPRINT` and update it after certificate
renewal. CodeSignTool selects the eSigner account's signing credential, so use
an account with one enrolled code-signing credential. The Windows runner
installs the SHA-256-pinned SSL.com CodeSignTool 1.3.3 ZIP. If SSL.com replaces
the archive, verify the new version and update the workflow pin and signer JAR
path together.

## Create a release

Keep these versions identical before tagging:

- `Cargo.toml` under `[workspace.package]`;
- `apps/courier-desktop/package.json`;
- `apps/courier-desktop/src-tauri/tauri.conf.json`.

Commit the version change and create the matching tag:

```bash
git tag courier-v0.1.2
git push origin courier-v0.1.2
```

The workflow rejects a release tag that does not exactly match `courier-v<application-version>`. Create a GitHub Release for that existing tag and publish it (mark it as a prerelease while the beta is ongoing). Publication starts the workflow; the five artifacts are uploaded to that release after they build, and the macOS artifacts are notarized automatically. If a job fails, use **Re-run failed jobs** from the workflow run after correcting the issue.

To rebuild a published release's Windows assets with the current signing
workflow, dispatch **Release Courier for Windows** from the default branch
and enter the published tag. It builds the tagged source and verifies the
Windows artifacts before attaching them to that release.
If the Intel macOS job needs a separate retry, dispatch **Release Courier
Desktop** from the default branch with the published tag. That dispatch
builds and notarizes only the Intel DMG.

## Release verification

After the publication-triggered workflow completes:

1. Confirm that the release has all five artifacts from builds of the tagged
   commit. When a platform build was retried in a separate workflow run,
   check that run's verification results.
2. On both Mac architectures, inspect the signature and notarization ticket:

   ```bash
   codesign --verify --deep --strict --verbose=2 "/Applications/Icy Seas Courier.app"
   spctl --assess --type execute --verbose=2 "/Applications/Icy Seas Courier.app"
   xcrun stapler validate "/Applications/Icy Seas Courier.app"
   ```

3. Install the Windows package on a clean Windows x64 account. Separately extract and launch the portable ZIP on a Windows x64 account with WebView2 installed. Run the AppImage on the oldest supported Linux distribution.
4. Run the complete acceptance sequence in `docs/beta-deployment.md` against the beta Registry.
5. Record the Courier version, artifact architecture, operating system, transfer ID, and result.

If either macOS job lacks a certificate or notarization secret, it fails before compiling instead of publishing an unsigned DMG.
