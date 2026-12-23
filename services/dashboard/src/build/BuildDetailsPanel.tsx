import { FileCode2 } from "lucide-react";
import type { BuildDetails } from "../types/contracts.gen";
import { TOOL_NAMES } from "./api";
import "./build-expert.css";

const SHOWN = 8;

/** Files, lines and error codes of a build failure; also used on the Build expert's own page. */
export function LocationsTable({ locations }: { locations: { path: string; line?: number | null; code?: string | null }[] }) {
  return (
    <>
      <table className="bx-table">
        <thead>
          <tr><th>File</th><th>Line</th><th>Error</th></tr>
        </thead>
        <tbody>
          {locations.slice(0, SHOWN).map((l, i) => (
            <tr key={`${l.path}:${l.line}:${i}`}>
              <td><FileCode2 size={12} /> {l.path}</td>
              <td>{l.line ?? "?"}</td>
              <td>{l.code ?? ""}</td>
            </tr>
          ))}
        </tbody>
      </table>
      {locations.length > SHOWN ? <p className="bx-muted">and {locations.length - SHOWN} more</p> : null}
    </>
  );
}

/** The Build expert's own fields on the shared failure page. */
export default function BuildDetailsPanel({ details }: { details: BuildDetails }) {
  const locations = details.locations ?? [];
  return (
    <section className="bx-details" aria-label="Build failure details">
      <p>Failed in <b>{TOOL_NAMES[details.tool] ?? details.tool}</b></p>
      {locations.length > 0 ? <LocationsTable locations={locations} /> : <p className="bx-muted">No file or line could be read from the log.</p>}
    </section>
  );
}
