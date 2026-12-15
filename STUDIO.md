# Dave’s portfolio Studio

The Studio edits all nine portfolio pages. Its page navigation follows the public website. The existing photos, galleries, statement, CV, and contact information are the starting content.

## Try the Studio locally

Use Python 3.10 or later. From the repository root, run these commands.

```shell
python -m pip install -r requirements.txt
python -m studio --demo
```

Open [the local Studio](http://127.0.0.1:8765/studio/) and select **Open local Studio**. Each launch creates a temporary collection unless you pass `--data-dir` with a folder outside the website checkout. Reuse that folder to keep local published versions across launches. Demo mode binds to this computer’s loopback address and publishes locally. Any local user who can open that address can enter the demo.

## Dave’s workflow

1. Select a page by name. On **Home**, use **Change photo** to choose a picture by sight or upload one. Edit its caption beside the picture. On **Bio**, edit the artist statement. On **CV** and **Contact**, edit text directly and open the options for a particular entry to move or remove it.
2. In **Paintings**, **Drawings**, **Sculptures**, **Multimedia**, or **Projects**, select a work to edit its details or replace its photo. Use **Add photos** for still JPEG, PNG, or WebP files up to 32 MiB and 40 megapixels each. Drag a work or use the position controls to reorder it. **Page additions** on every tab lets Dave add headings, paragraphs, links and photographs before or after its main content. Each editing window starts with the latest publication.
3. Open **Preview** and switch between **Laptop** and **Phone**. Both show the same draft with the same pictures and captions. A wide gallery reads down each of three columns, then across to the next. At a typical phone width, the works appear in one column in that same sequence.
4. To finish another day, use **File → Save for now**. The downloaded ZIP includes all nine pages and the web-size photos they use, up to 64 MiB per copy. Keep the file somewhere private. **File → Open saved copy** opens it on any device that has the file. Closing or reloading the editor starts a fresh edit next time. If upgrading a Studio with an older shared draft, **File → Download earlier draft** recovers that work.
5. Select **Publish**, review the confirmation, then publish the version. The local demo’s visitor view updates on this computer. In GitHub mode the Studio confirms submission to GitHub and GitHub Pages deploys it.
6. In **Version history**, use **Preview** to look through an earlier site. Restore brings back all nine pages together in the editor. Publishing the restoration creates a new version and preserves the intervening history.

## Host it for Dave

Run one Studio instance behind HTTPS. GitHub publishing mode can use temporary disk space. The service rebuilds published versions from the repository at startup. A free host that clears its disk on restart or idle sleep can lose an open editing session. Dave can sign in again and reopen a downloaded copy. The public portfolio continues to run on GitHub Pages. The entry at `davejaros.com/studio/` forwards to the editor on Render. The Google OAuth redirect URI for this deployment is `https://dave-jaros-studio.onrender.com/studio/callback`.

| Setting | Value |
| --- | --- |
| `STUDIO_PUBLIC_ORIGIN` | Exact external HTTPS origin of the Studio |
| `STUDIO_DATA_DIR` | Optional in GitHub mode. Standalone mode requires a private, persistent directory outside the checkout to retain its published versions |
| `STUDIO_ARTIST_EMAIL` | Dave’s Google account email address |
| `STUDIO_GOOGLE_CLIENT_ID`, `STUDIO_GOOGLE_CLIENT_SECRET` | Google OAuth web application credentials |
| `STUDIO_PUBLISH_MODE` | `github` to update the existing Pages site, or `standalone` to serve the published portfolio from this app’s root |
| `STUDIO_GITHUB_REPOSITORY`, `STUDIO_GITHUB_BRANCH` | In GitHub mode, the repository and the branch configured as the Pages publishing source |
| `STUDIO_GITHUB_TOKEN` | In GitHub mode, a server-side token with Contents write access scoped to that one repository |

Register the Studio origin followed by `/studio/callback` as the exact Google redirect URI. Use two-step verification on Dave’s Google account. The hosted Studio checks Google’s verified email against the configured artist account. Session cookies are HTTPS-only and expire after eight hours. Configure the proxy’s access logs to omit OAuth callback query strings.

Install the requirements and launch the hosted WSGI entry point. This example listens on loopback behind a same-host HTTPS proxy. Use the host’s private bind address and assigned port as needed.

```shell
waitress-serve --listen=127.0.0.1:8080 --max-request-body-size=67108864 --call studio.server:from_env
```

In GitHub mode, a publish writes the approved portfolio pages, their web-size JPEGs and a machine-readable copy of the published layout in a single commit. The initial site and each subsequent Studio publication can be recovered using commit history. Configure GitHub Pages to deploy the selected branch. A successful Studio message confirms the commit. GitHub Pages reports deployment status separately.

## Photos and recovery

The private directory holds temporary edits, photos, a cache of published versions and a separate session database. A new editor window starts from the published portfolio. Sign-out clears the session’s temporary edits, and expired edits are cleaned up when the next editing session starts. Downloaded copies contain web-size photos up to 2,000 pixels with camera/location metadata removed. Anyone with a downloaded file can read it. For a standalone deployment, back up the portfolio database using SQLite’s backup facility or back up the directory while the service is stopped.

The existing static repository already contains public original JPEGs. Publishing through the Studio switches gallery links to processed copies. The older files, old URLs, and Git history need a separate cleanup approved by the site owner. Removing a piece from the gallery cannot recall copies already obtained by visitors.

## Checks

```shell
python -m unittest discover -s tests -v
```
