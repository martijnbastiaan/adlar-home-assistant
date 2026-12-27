# Adlar Aurora III in Home Assistant

Local monitoring of an Adlar Castra Aurora III heat pump in Home Assistant, over
Modbus and without a cloud service. The repository also contains a register map
and two small tools for exploring the unit.

**Everything here only reads.** Nothing in this repository changes a setting on
the heat pump.

Tested on one 7 kW Aurora III with a Waveshare RS485 gateway and Home Assistant
2026.12. The Aurora I and II are different machines with different registers, so
this won't work on them. This is an unofficial project, not connected to Adlar.

## Contents

| File | Purpose |
|---|---|
| `adlar_monitoring.yaml` | Home Assistant package with all sensors |
| `adlar_dashboard.yaml` | "Warmtepomp" dashboard, built-in cards only |
| `adlar_dashboard_package.yaml` | Adds the dashboard to the sidebar, plus chart colours |
| `aurora3_registers.csv` | Register map |
| `aurora3_probe.py` | Reads all known register blocks once |
| `aurora3_sniff.py` | Listens to the traffic between the JAN module and the heat pump |

You get power, heat output, COP, water temperatures, flow, pressure, pump and fan
speed, compressor frequency, energy totals, error codes and the heating curve.
The dashboard and the displayed sensor names are in Dutch. To see the English
sensor names, remove the `homeassistant: customize:` block from
`adlar_monitoring.yaml`.

## 1. Connect the gateway

You need an RS485 gateway. These steps are for the Waveshare RS232/485 TO WIFI
(POE) ETH (B); others should work with the same serial settings.

> [!WARNING]
> Switch the heat pump off on its display and wait until the compressor and fan
> have stopped. Then switch off its breaker, and unplug the JAN and the gateway.
> Never change wires while something is powered. In freezing weather, keep the
> power off only briefly, because frost protection needs it. Check with Adlar
> what this means for your warranty.

Connect the gateway to the terminals marked **MODBUS** on the JAN module, next to
the existing wires:

| JAN | Gateway |
|---|---|
| A | A |
| B | B |
| GND | GND |

Use one twisted pair for A and B. Make sure nothing from the JAN ends up in the
gateway's `6-36V` terminal, right next to `A`.

Gateway settings:

| Setting | Value |
|---|---|
| Serial | 9600 baud, 8 data bits, no parity, **2 stop bits** |
| Network | TCP server, port 8899 |
| Data transfer mode | Transparent Mode |
| WiFi mode | AP Mode, secured with WPA2 |
| Ethernet (if wired) | Enabled, `WAN port` |

Give the gateway a fixed address in your router. Don't make its port reachable
from the internet: Modbus has no password.

## 2. Install in Home Assistant

1. Make sure `configuration.yaml` contains this. If you already have a
   `homeassistant:` section, add only the `packages` line to it.

   ```yaml
   homeassistant:
     packages: !include_dir_named packages
   ```

2. Copy the files to your Home Assistant:

   | File | Destination |
   |---|---|
   | `adlar_monitoring.yaml` | `/config/packages/` |
   | `adlar_dashboard_package.yaml` | `/config/packages/` |
   | `adlar_dashboard.yaml` | `/config/dashboards/` |

3. In `adlar_monitoring.yaml`, set `host` to your gateway's address.
4. In the same file, replace `sensor.p1_net_electricity_point` (W) and
   `sensor.p1_net_electricity_cumulative` (kWh) with the sensors of your own
   electricity meter. They are only used for the two "Overig" sensors, the
   consumption of the rest of the house. Without a meter, remove those two.
5. Check the configuration and restart Home Assistant.

The average COP for hot water has no value until the unit has made hot water.

## 3. Energy charts (optional)

These two cards stack the heat pump and the rest of the house. Add them to a
dashboard with **Add card > Manual**:

```yaml
type: statistics-graph
title: Vermogen (24u)
chart_type: bar-stack
period: 5minute
days_to_show: 1
stat_types: [mean]
min_y_axis: 0
entities:
  - entity: sensor.adlar_electrical_power
    name: Warmtepomp
    color: "#f4bd4a"
  - entity: sensor.overig_elektrisch_vermogen
    name: Overig
    color: "#4269d0"
```

```yaml
type: statistics-graph
title: Stroomverbruik
chart_type: bar-stack
stat_types: [change]
energy_date_selection: true
min_y_axis: 0
unit: kWh
entities:
  - entity: sensor.adlar_electricity_total
    name: Warmtepomp
    color: "#f4bd4a"
  - entity: sensor.overig_stroomverbruik
    name: Overig
    color: "#4269d0"
```

The second card follows the date picker, so it needs an `energy-date-selection`
card on the same page.

## Using it together with the JAN module

The JAN and Home Assistant both ask questions on the same line, and Modbus RTU
isn't made for that. Their messages can collide.

- The package uses address **251** and the JAN uses address **1**. The heat pump
  answers to both, which keeps the replies apart. Don't change it to 1.
- The package leaves 300 ms between requests, to leave room for the JAN.
- The JAN may still stop. It did here during a test with faster reads, and
  [other owners](https://gathering.tweakers.net/forum/list_messages/2166616)
  report that the Adlar app stops updating. The 300 ms pause hasn't been tested
  with the JAN connected.

If you need both, use an RS485 hub for **two masters and one slave**. Owners on
that forum report good results with one. The common type with one master and two
slaves is the wrong way round. Without the JAN, Home Assistant works fine, but
the Adlar app and Adlar's remote support don't.

## Register map

`aurora3_registers.csv` has 463 registers. The `status` column says how certain
each one is:

| Status | Meaning |
|---|---|
| confirmed on Aurora III | Checked against other measurements or behaviour |
| seen on Aurora III | Read from an Aurora III, meaning taken from Adlar's list |
| read by JAN on Aurora III, ... | The JAN reads it; the meaning is inferred or unknown |
| Adlar list only | In Adlar's list, not seen in use |
| matched to Adlar menu / inferred / known on Grant, untested | Educated guess |
| reserved, unknown | No known meaning |

The most useful ones:

| Type | Address | Meaning | Scale |
|---|---|---|---|
| input | 42 / 43 | Water temperature, return / supply | 0.1 °C |
| input | 62 | Water pump speed | 1 % |
| input | 64 | Water flow | 0.1 m³/h |
| input | 1206 | Electricity used for heating (32-bit) | 0.01 kWh |
| input | 1212 | Heat delivered for heating (32-bit) | 0.01 kWh |
| input | 1230 | Electrical power (32-bit) | 1 W |
| input | 1234 | Heat output (32-bit) | 1 W |
| holding | 6123 | 1: use the unit's own heating curve | |
| holding | 6201 / 6202 | Heating curve, outdoor temperatures | 1 °C |
| holding | 6203 / 6204 | Heating curve, matching water temperatures | 1 °C |

32-bit values have the high word first. Register 1238 is the unit's own COP. It
averaged 14 % higher than heat output divided by electrical power, so the package
calculates the COP itself.

> [!CAUTION]
> Don't write to the 6000 range. It holds installer settings such as compressor
> limits, and most of them are unidentified. Never write to 2104 either.

### Who makes it

The unit appears to be made by [Axen](https://www.axen-heatpump.com/), a Chinese
heat pump manufacturer. Neither Adlar nor Axen has confirmed this. The evidence:

- The controller of the Grant Aerona 290 calls its outdoor unit's registers
  `AXEN_REGISTER_<n>`, according to
  [this register map](https://github.com/LeeNuss/econext-gateway/blob/main/docs/MODBUS_REGISTER_MAP.md).
  Those registers largely match the Aurora III's, and part of the map here comes
  from there.
- An Aurora III owner
  [recognised their control panel](https://gathering.tweakers.net/forum/list_message/84056354#84056354)
  in [Axen's photo of its Model X](https://www.axen-heatpump.com/uploads/image/20240731/model-x-monobloc-air-to-water-heat-pump-8.jpeg).

## Tools

Both need only Python 3, and write their results to `tmp/`.

```sh
# Listen only. Pause Home Assistant's polling first; stop with Ctrl-C.
python3 aurora3_sniff.py <gateway-address>

# Read all known blocks once, without writing anything.
python3 aurora3_probe.py <gateway-address> --rtu
```

The probe has only been tested on a simulated unit so far. Pause Home Assistant's
polling before you use it.

## Problems

| Symptom | Check |
|---|---|
| No values at all | Transparent Mode, 2 stop bits, port 8899; swap A and B with the power off |
| Gateway unreachable over Ethernet | AP Mode and `WAN port`; here it dropped off the network in STA mode |
| Values go missing now and then | Another device on the line, such as the JAN |
| Pump near 100 % with low flow | Closed radiator valves, a dirty filter or a kinked hose |

## Licence

[MIT](LICENSE), except for `aurora3_registers.csv`. Part of that file comes from a
project with a noncommercial licence (the first source below), so it may only be
used for noncommercial purposes.

## Sources

The register map combines my own measurements with:

- [LeeNuss/econext-gateway](https://github.com/LeeNuss/econext-gateway), the
  Grant Aerona 290 register map. Licensed under the
  [PolyForm Noncommercial License 1.0.0](https://polyformproject.org/licenses/noncommercial/1.0.0).
  Required Notice: Copyright 2026 Linus Reitmayr (https://github.com/LeeNuss/econext-gateway)
- [Ambrosiussen/Adlar-Castra-Aurora-III-HomeAssistant](https://github.com/Ambrosiussen/Adlar-Castra-Aurora-III-HomeAssistant)
- [OnnoTimmermans/HA-modbus-Adlar-aurora-Pro-III](https://github.com/OnnoTimmermans/HA-modbus-Adlar-aurora-Pro-III)
- [hhi/org.hhi.adlar-heatpump](https://github.com/hhi/org.hhi.adlar-heatpump)
