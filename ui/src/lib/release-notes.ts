export interface ReleaseBreakingChange {
  title: string;
  description: string;
  action: string;
}

export interface Release {
  version: string;
  date: string;
  summary: string;
  newFeatures: readonly string[];
  breakingChange?: ReleaseBreakingChange;
}

/**
 * The single source of truth for the release notes shown in the Admin Console.
 * Update this object for each release; the sidebar label, unread state, and
 * dialog content are derived from it.
 */
export const releaseNotes: Release = {
  version: "2.3.8",
  date: "2026-12-22",
  summary:
    "OpenRAG 2.3.8 uses less memory on large PDFs, keeps a file's metadata when the file is replaced, and can store uploaded files in an S3-compatible bucket. It also makes OIDC sign-in and failed-login lockouts more reliable.",

  newFeatures: [
    "Uploaded files can be kept in a bucket of an S3-compatible store instead of on disk. A script copies the files already uploaded.",
    "Administrators can manage the members of any partition without being a member of it.",
    "Replacing a file keeps its metadata, including its creation date and title.",
    "Large PDFs use less memory with Marker, and a very long PDF no longer holds back the shorter ones waiting behind it.",
    "Search no longer returns passages from an earlier version of a replaced file.",
    "Spreadsheets can be downloaded from a chat answer's sources.",
    "An indexing callback says what failed and whether sending the same file again can help.",
    "A failed-login lockout no longer blocks valid generated API tokens or OIDC sessions from the same address.",
    "Logging out of Chat ends the OpenRAG session on the server, and OIDC logins keep working after the identity provider changes its signing key.",
  ],
  breakingChange: {
    title: "Stop indexing before you upgrade",
    description:
      "Database migrations change how uploaded files are recorded, so the previous release must be stopped, with its indexing finished, before they run. The multiQuery and HyDE retrievers are removed: every query is searched once. Replacing a file no longer drops the metadata keys the request leaves out. Every PDF parser converts only the first 2,000 pages. On Kubernetes, the chart pins the bundled PostgreSQL to version 18 and refuses a POSTGRES_AUTO_CREATE_DB that disagrees with autoCreateDatabase.",
    action:
      "Read the 2.3.8 sections of the upgrade guide before upgrading, and the 2.3.6 sections too when coming from 2.3.5 or earlier. Stop uploads and wait until no indexing task is active, then stop every API and MCP server of the previous release. On a shared Ray cluster, recreate the Ray pods or retire the previous indexer actors. With OIDC, if the API or PostgreSQL does not run in UTC, empty the oidc_sessions table before starting the new release. A rollback needs a database downgrade first.",
  },
};

export const LAST_VIEWED_RELEASE_NOTES_KEY = "openrag:last-viewed-release-notes-version";

export function hasViewedRelease(version: string): boolean {
  try {
    return localStorage.getItem(LAST_VIEWED_RELEASE_NOTES_KEY) === version;
  } catch {
    // Local storage can be disabled by the browser. The dialog remains usable;
    // the badge simply stays visible until storage is available again.
    return false;
  }
}

export function markReleaseAsViewed(version: string): void {
  try {
    localStorage.setItem(LAST_VIEWED_RELEASE_NOTES_KEY, version);
  } catch {
    // Treat storage as an enhancement rather than blocking access to notes.
  }
}

export function formatReleaseDate(date: string): string {
  return new Intl.DateTimeFormat("en-US", {
    month: "long",
    day: "numeric",
    year: "numeric",
    timeZone: "UTC",
  }).format(new Date(`${date}T00:00:00Z`));
}
