const { app, BrowserWindow } = require('electron');
const path = require('path');

app.commandLine.appendSwitch('force-renderer-accessibility');

app.whenReady().then(() => {
  const win = new BrowserWindow({
    width: 900,
    height: 650,
    x: parseInt(process.env.WIN_X || '50', 10),
    y: parseInt(process.env.WIN_Y || '50', 10),
    title: 'c=0 v=',
    webPreferences: { sandbox: false },
  });
  win.loadFile(path.join(__dirname, '..', 'page.html'));
});

app.on('window-all-closed', () => app.quit());
