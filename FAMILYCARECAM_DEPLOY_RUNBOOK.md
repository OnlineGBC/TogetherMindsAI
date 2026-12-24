# FamilyCareCam deploy runbook

FamilyCareCam runs in the **same Google Cloud project as the TogetherMindsAI app**
(`togethermindsai-python`). It is a separate Cloud Run service named `familycarecam`.
Always pass `--project togethermindsai-python` on every `gcloud` command, and never
change the active gcloud configuration.

Facts below were recorded on 2026-11-22/23. Re-check anything marked **CHECK** before
you rely on it.

## 1. What is shared and what is separate

| Thing | Shared with the old app? |
|---|---|
| Cloud SQL database `togethermindsai-db` (same `DATABASE_URL`) | Shared. Accounts and sessions are the same rows. |
| Secrets in Secret Manager (`SECRET_KEY`, `FIELD_ENCRYPTION_KEY`, sign-in ids, Stripe, LiveKit, AssemblyAI) | Shared. |
| Service account `togethermindsai-sa` | Shared. |
| Recordings bucket `togethermindsai-recordings` | Shared. |
| LiveKit server (VM `tmai-rtc`) | Shared. One server, one key pair. |
| Stripe (live keys, pinned to `:2`) | Shared. |
| Cloud Run service | **Separate**: `familycarecam`. |
| Image | **Separate**: `.../togethermindsai-repo/familycarecam:familycarecam`. |
| Web address | **Separate**: `https://familycarecam.onlinegbc.com`. |
| Android app | **Separate**: package `com.onlinegbc.familycarecam`. |

What sharing means: a change to a shared secret or to the database can affect the old
app. Treat those as changes to both apps.

The old app (`togethermindsai`, branch `main-therapist-conf`, tm.onlinegbc.com) must
never be touched by a FamilyCareCam deploy. Baseline on 2026-11-22: revision
`togethermindsai-00245-5pq` at 100% traffic. **CHECK** the current revision before
you start (step 2.4) and use that one as the "unchanged" reference.

## 2. Before every deploy

Run these from the repo folder.

1. Be on the right branch and have nothing uncommitted:
   `git branch --show-current` must print `FamilyCareCam`, and `git status -sb`
   must show it in sync with `origin/FamilyCareCam`.
2. Run the whole test suite. Do not deploy if anything fails:
   `python -m pytest tests/ -q`
3. Check the app starts for real, outside the test harness. The startup code runs at
   import time and tests skip it:
   `python -c "import TogetherMindsAI"` with the local secrets set
   (`sops exec-env sops.env 'python -c "import TogetherMindsAI"'`).
4. Record the old app's live revision, so you can prove it did not change:
   `gcloud run services describe togethermindsai --region us-central1 --project togethermindsai-python --format="value(status.traffic[0].revisionName,status.traffic[0].percent)"`
5. Record the current `familycarecam` revision (your rollback target):
   `gcloud run services describe familycarecam --region us-central1 --project togethermindsai-python --format="value(status.traffic[0].revisionName)"`

## 3. Deploy

Pushing to git does **not** deploy. Deploying is a separate step.

```
gcloud builds submit --config cloudbuild.yaml --project togethermindsai-python
```

`cloudbuild.yaml` builds the image, pushes it, and deploys the service `familycarecam`.
It sets `EHR_ENABLED=false` and `PUBLIC_BASE_URL=https://familycarecam.onlinegbc.com`.
Because it uses `--set-env-vars`, every setting is replaced on each deploy, so any new
plain setting must be added to that line in `cloudbuild.yaml`.

Expect about 4 to 5 minutes.

**After the first deploy only (done once on 2026-11-23, but check it):** the build's
`--allow-unauthenticated` did not save public access, and the service answered 403.
If you see 403, run:

```
gcloud run services add-iam-policy-binding familycarecam --region us-central1 --member=allUsers --role=roles/run.invoker --project togethermindsai-python
```

## 4. Verify after deploy

1. These pages must return 200 and say FamilyCareCam, not TogetherMindsAI:
   `/welcome`, `/session/join`, `/feedback`, `/privacy`, `/tos`, `/login`
   on `https://familycarecam.onlinegbc.com`.
2. `https://familycarecam.onlinegbc.com/.well-known/assetlinks.json` must list package
   `com.onlinegbc.familycarecam` and four fingerprints: the upload key
   (`87:F0:7F:B0:...:7E:21`) and the three Play App Signing certificates.
3. The old app is unchanged. Run step 2.4 again. The revision and 100% traffic must
   match what you recorded. `https://tm.onlinegbc.com/welcome` must return 200.
4. A real run on two devices (this cannot be checked by tests):
   - Sign in on a phone or computer, press **Start watching**, note the Session ID.
   - On a second device, enter the Session ID, accept consent, and allow the camera.
   - The first device must show the second device's picture. The second device must
     not show the first device's picture.
   - Test on a single computer only with the other microphone muted, or you will get
     feedback noise.

## 5. Roll back

Roll back the new service first. Do not touch git until traffic is safe.

1. Send traffic to the previous revision (recorded in step 2.5):
   `gcloud run services update-traffic familycarecam --to-revisions=<REVISION>=100 --region us-central1 --project togethermindsai-python`
2. Check the pages in step 4.1 again.
3. Only then, if the code itself must go back, revert the commit in git and push.

To remove the whole service (the new app only, never the old one):
`gcloud run services delete familycarecam --region us-central1 --project togethermindsai-python`

The old app's rollback point, if it was ever disturbed, is the revision you recorded in
step 2.4 (baseline: `togethermindsai-00245-5pq`):
`gcloud run services update-traffic togethermindsai --to-revisions=<REVISION>=100 --region us-central1 --project togethermindsai-python`

## 6. Shared secrets: rules

- **Never edit a secret in place.** Add a **new version** and keep the old one.
  To undo, disable the new version; `latest` then points to the old one again.
- Cloud Run reads `latest` only when an instance starts, so a new secret version takes
  effect on the next deploy or restart.
- **CORS_ALLOWED_ORIGINS** must include `https://familycarecam.onlinegbc.com`, or the
  page loads but live connections silently never start. It is shared with the old app,
  so keep every existing address when you add one. After adding a version, read it back
  byte for byte against the old version plus your addition.
- **Google and Microsoft sign-in:** a new web address must be registered as a sign-in
  return address in both apps. FamilyCareCam sends exactly four, each on
  `https://familycarecam.onlinegbc.com`: `/auth/google/callback`, `/auth/microsoft/callback`,
  `/client/auth/google/callback` and `/client/auth/microsoft/callback`.
- **Stripe** is live, shared with the old app, and pinned to version `:2` in
  `cloudbuild.yaml`. To switch to test mode, set the four pinned secrets back to `:1`
  and redeploy. Test paid flows for free with the 100%-off promotion code kept in the
  admin console (`/accessadmin`). Do not write the code in this file.
- **LiveKit:** both apps use one key pair on the shared VM `tmai-rtc`. Giving
  FamilyCareCam its own pair means adding a line under `keys:` in `livekit.yaml` on the
  VM and restarting the livekit container. SSH to the VM goes through IAP only:
  `gcloud compute ssh tmai-rtc --zone us-central1-a --tunnel-through-iap --project togethermindsai-python`
- **Video needs `ASSEMBLYAI_API_KEY` to be non-empty** even though caregivers never use
  speech-to-text. Without it, video is switched off.
- **Check the Stripe webhook:** the live Stripe webhook points at `tm.onlinegbc.com`.
  **CHECK** that payments made on FamilyCareCam are handled by that endpoint, since both
  apps share the database. This is not confirmed.

## 7. Domain and DNS

- Domain mapping `familycarecam.onlinegbc.com` was Ready on 2026-11-23.
- DNS: a CNAME `familycarecam` pointing to `ghs.googlehosted.com`, set to **DNS only**
  (no proxy) at the DNS provider.
- A new certificate can fail the first time if DNS has not spread yet. Wait, then check
  the mapping again.

## 8. Recording retention (so you know what a deploy keeps)

- A recording is kept 30 days after the session's last stop, then deleted.
- A caregiver session row is kept 30 days after creation, or until its recording's
  deadline plus 7 days if a recording extends it. Other roles keep 6 years.
- The audit log is kept 6 years.

## 9. Android release

The Android app is a Trusted Web Activity for `familycarecam.onlinegbc.com`.

- Package: `com.onlinegbc.familycarecam`. Version name `1`, version code `1`.
  **Raise the version code for every Play upload.** Play rejects a repeat.
- Minimum Android version 24. Play rejects 23.
- Signing key: `C:\Users\raja\familycarecam.keystore`, alias `familycarecam`. It is
  outside the repo on purpose. **Back it up somewhere safe.** If it is lost, the upload
  key can only be replaced through Play support.
- The package, host, name, and icons are checked by `tests/test_android_package.py` and
  `tests/test_familycarecam_icons.py`. Run the test suite before building.
- **How it is built:** the project was generated by Bubblewrap
  (`"generatorApp": "bubblewrap-cli"` in `twa-manifest.json`). From the repo folder,
  `bubblewrap build` reads `twa-manifest.json` and produces `app-release-bundle.aab` (the
  file Play takes) and `app-release-signed.apk` (for installing directly). It asks for the
  keystore and key passwords. **CHECK** that Bubblewrap is installed on this machine and
  that this is the command used for the existing bundle; neither is confirmed.
- **Raising the version:** edit `appVersionCode` and `appVersion` in `twa-manifest.json`
  before building, then confirm `versionCode` and `versionName` in `app/build.gradle`
  match. `tests/test_android_package.py` expects the values in the repo, so update that
  test in the same commit.
- **After any Bubblewrap update or re-generation:** check that the package name, host,
  name, theme colours, icons and `minSdkVersion` 24 are still the FamilyCareCam ones, by
  running the test suite.
- The `.aab` and `.apk` files are gitignored. They are not in the repo; the copies in the
  folder are local builds. The bundle dated 2026-11-28 22:15 was built after the last
  Android commit (`5e35385`, `minSdkVersion` 24).
- With Play App Signing, a Play install is signed by Google's certificates, not your
  upload key. All three Play certificates and the upload key must stay in the
  `assetlinks.json` route, or the app shows a browser address bar.
- Check the install: install from Play, open the app, and confirm there is **no**
  address bar at the top. An address bar means the domain link failed. Open
  `/.well-known/assetlinks.json` and compare its fingerprints with Play Console, under
  Protected with Play, App signing.

## 9a. What a deploy changes in the Android app

The app is a Trusted Web Activity: a thin Android shell that opens
`https://familycarecam.onlinegbc.com`. So a `gcloud` deploy (section 3) changes what app
users see **the next time they open the app**. No Play release and no new `.aab` is
needed. A cached page can delay it until the next load. There is no Play review step, so
a bad deploy reaches app users at once; the checks in sections 2 and 4 are the safeguard.

**A deploy alone is enough for:** pages, wording, video behaviour, billing, emails,
transcripts, retention, and `assetlinks.json` (it is served by the website).

**A new Play upload (new `.aab`, higher version code) is needed for:**
- the package name, app name, or the Android launcher icon;
- theme and status bar colours, the splash screen, or screen orientation;
- the minimum Android version;
- notification or permission settings in the Android manifest;
- a change of web address (domain).

Changing `static/manifest.json` or the web icons updates the web page only. The Android
launcher icon and name come from the Android build.

**One deploy can break every Android user:** `assetlinks.json` is what hides the browser
address bar. If a deploy drops a fingerprint, the app shows an address bar for everyone
on that signing key. Section 4.2 checks it after every deploy.

## 10. Still open

- A real two-device video test on the live address (step 4.4).
- A real Stripe charge on a normal split that collects money, not $0.
- The Android install check (section 9).
- Confirm which web address the Stripe webhook and partner payouts use (step 6).
