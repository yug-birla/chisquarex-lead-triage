import '@testing-library/jest-dom/vitest';
import { getByRole } from '@testing-library/dom';

// Pay Testing Library's one-time role-query initialization (ARIA role tables, accessible-name
// and visibility computation in jsdom) once per test file, here, instead of inside the
// first test's 1 s findBy* window. Measured: first ByRole query ~150 ms cold vs ~7 ms warm;
// under CPU contention that cold cost made the first test of a file intermittently time out
// (DEBUG_LOG 2026-12-03, M14). Timeouts are unchanged.
const warm = document.createElement('div');
warm.innerHTML =
  '<main><h1>w</h1><nav><a href="/x">link</a></nav><table><thead><tr><th>h</th></tr></thead>' +
  '<tbody><tr><td>c</td></tr></tbody></table><label>f<input></label><button>b</button>' +
  '<select aria-label="s"><option>o</option></select><p role="status">st</p></main>';
document.body.appendChild(warm);
for (const [role, name] of [['link', 'link'], ['button', 'b'], ['columnheader', 'h'], ['textbox', 'f'], ['combobox', 's'], ['heading', 'w']]) {
  getByRole(warm, role, { name });
}
getByRole(warm, 'status');
warm.remove();
