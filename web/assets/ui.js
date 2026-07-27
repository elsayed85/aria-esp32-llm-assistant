/* The handful of facts several modules need to agree on.

   One mutable object rather than exported `let`s, because ES module bindings are read-only
   for importers: the orb has to *read* the live state every animation frame while the
   WebSocket writes it. Everything else stays inside its own module.

     state    the current UI state name, straight from the contract ('' until the first set)
     inCall   is a hands-free call live? (drives the halo, the badge, the composer lock)
     busy     anything other than idle
     preview  /?preview mode: the state is pinned, so live WS events must not overwrite it
*/
export const ui = { state: '', inCall: false, busy: false, preview: false };
