'use strict';

const { main } = require('../../../server/index.js');

async function run() {
  // Closing the parent IPC channel releases only this fixture's server.
  const stop = new Promise(resolve => process.once('disconnect', resolve));
  let host;
  try {
    host = await main(process.argv.slice(2));
    if (process.connected) process.send({ port: host.port });
    await stop;
  } catch (error) {
    if (process.connected) process.send({ error: error.message });
    process.exitCode = 1;
  } finally {
    if (host) await host.close();
    if (process.connected) process.disconnect();
  }
}

void run().catch(error => {
  console.error(error);
  process.exitCode = 1;
  if (process.connected) process.disconnect();
});
