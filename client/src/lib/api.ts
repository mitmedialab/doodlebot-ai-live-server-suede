  /** How far the robot is through a sketch's drawing. */
  export type DrawingProgress = {
    color: string;
    /** Commands finished; the robot is on the one at this index. */
    completed: number;
    /** Every command's ink (mm), empty for those that draw nothing. Only sent on
     *  the first message about a drawing. */
    segments?: [number, number][][];
  };

  export type SSEPayload = {
    sketch: string;
    session: string;
    status?: "approved" | "innapropriate" | "complex";
    companions?: string[];
    vectorization?: string;
    robot?: string;
    color?: string;
    drawing?: DrawingProgress;
  };

  // The pages are served by the same server they talk to, so every request uses
  // a path relative to the page ("./sketch", not "/sketch"): that keeps working
  // when the server is mounted under a prefix, as in production (…/live/).

  // Server resource ids are opaque hashes, resolved to `./resource/<id>`. But a
  // caller (e.g. the visual test harness) may hand us an identifier that is
  // *already* a usable URL — a bundled asset path (`/src/…`, `./…`), an absolute
  // URL, or an inline `data:`/`blob:` payload. Pass those straight through rather
  // than wrapping them into a bogus `./resource/data:…` request.
  export const resourceURL = (identifier: string) =>
    /^(https?:|data:|blob:|[./])/.test(identifier)
      ? identifier
      : `./resource/${identifier}`;
