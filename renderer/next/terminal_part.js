'use strict';

// Everything a terminal needs from its library, built as a script and a style of their own.
require('@xterm/xterm/css/xterm.css');
const { Terminal } = require('@xterm/xterm');
const { FitAddon } = require('@xterm/addon-fit');
const { Unicode11Addon } = require('@xterm/addon-unicode11');
const { WebglAddon } = require('@xterm/addon-webgl');

module.exports = { Terminal, FitAddon, Unicode11Addon, WebglAddon };
