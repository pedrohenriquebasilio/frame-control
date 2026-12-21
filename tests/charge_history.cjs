const test = require('node:test');
const assert = require('node:assert/strict');
const {describe} = require('../ui/charge-history.js');
const {metrics} = require('../ui/control-center.js');

test('temperature shows the same sensor, load, comparison and zone-specific trip', () => {
  const reading = {temp:93, tempSource:{type:'cpu3_top_thermal', zone:'thermal_zone9', trips:[{kind:'hot', limitC:92}]},
    performance:{cpuPercent:0, gpuMHz:600}, tempTrend:{previous:88, seconds:31}};
  const context = metrics(reading).temperatureContext;
  for (const text of ['cpu3_top_thermal (thermal_zone9)', '88 °C → 93 °C in 31 s', 'CPU 0%', 'GPU clock 600 MHz', 'hot 92 °C reached'])
    assert.ok(context.includes(text), context);
  const missing = metrics({temp:93}).temperatureContext;
  assert.match(missing, /Unknown zone.*No comparable.*CPU Unavailable.*No hot or critical limit/s);
  assert.doesNotMatch(missing, /running hot|normal|safe/i);
});

test('requests, failed commands, gaps and boot changes are distinct', () => {
  assert.match(describe({request:'poweroff',outcome:'terminal'})[1], /requested.*confirmation/);
  assert.match(describe({request:'suspend',outcome:'failed'})[1], /command failed/);
  const row = {before:{at:1,percent:90},at:200,percent:0,status:'Discharging'};
  assert.match(describe(row)[1], /Gap · 90% → 0%/);
  assert.match(describe(row)[2], /Sleep status unknown/);
  assert.match(describe({...row,reboot:true})[2], /New boot observed/);
  assert.match(describe({...row,sleeps:1})[2], /Sleep and resume observed/);
});
