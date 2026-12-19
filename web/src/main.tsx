import '@fontsource-variable/lexend/wght.css';
import '@fontsource-variable/red-hat-mono/wght.css';
import '@fontsource-variable/red-hat-mono/wght-italic.css';
import '@fontsource-variable/nunito-sans/wght.css';
import '@fontsource-variable/nunito-sans/wght-italic.css';
import './styles/tokens.css';
import './styles/base.css';
import './styles/layout.css';
import './styles/list.css';
import './styles/dialogs.css';
import './styles/entry-reading.css';

import { render } from 'preact';
import type { FetchLike } from './api/client';
import { App } from './App';
import { initApi } from './state/app';

async function transport(): Promise<FetchLike> {
  if (import.meta.env.MODE === 'mock') {
    const { installMock } = await import('./mock');
    return installMock();
  }
  return (input, init) => window.fetch(input, init);
}

const root = document.getElementById('app');
if (root === null) throw new Error('index.html has no #app element');

initApi(await transport());
render(<App />, root);
