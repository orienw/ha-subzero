<!-- ha-marketplace:exclude-start -->
# Sub-Zero for Home Assistant

<img src="custom_components/subzero/brand/icon.png" alt="Sub-Zero integration icon" width="72">

[![Latest stable release](https://img.shields.io/github/v/release/orienw/ha-subzero?sort=date&style=for-the-badge&label=stable&color=blue)](https://github.com/orienw/ha-subzero/releases/latest)
<!-- ha-marketplace:exclude-end -->

Monitor and control Wi-Fi-connected **Sub-Zero**, **Wolf**, and **Cove** appliances in Home Assistant.

This is an unofficial cloud integration and is not affiliated with Sub-Zero Group. It connects over the internet using your existing Sub-Zero Group Owner account and does not require Bluetooth. Local-only control is not supported.

## What it supports

Entities are created automatically from what each appliance reports, and new entities appear if additional properties are reported later. Installing, restarting, or reconnecting the integration never changes appliance settings on its own.

<table role="presentation">
  <tr>
    <td valign="top"><img src="docs/images/refrigerator-controls.png" alt="Sub-Zero refrigerator controls in Home Assistant" width="370"></td>
    <td valign="top"><img src="docs/images/refrigerator-sensors.png" alt="Sub-Zero refrigerator sensors, doors, and filters in Home Assistant" width="370"></td>
  </tr>
</table>

| Appliance | Controls and sensors |
| --- | --- |
| [Refrigerators and freezers](docs/reference.md#refrigerators-and-wine-storage) | Temperature setpoints and climate entities, door sensors, air and water filters, air filter reset, ice maker modes, Sabbath and vacation modes, crisper settings, humidity control, night mode, accent lighting, air purification, internal water dispenser, and door-open delay |
| [Wine storage](docs/reference.md#refrigerators-and-wine-storage) | Per-zone temperature setpoints, climate entities, display temperatures, door sensors, temperature alerts, and operating modes |
| [Dedicated ice makers](docs/reference.md#dedicated-ice-makers) | Ice maker on/off, status sensor, delay schedules, door status and door-open delay, water filter status, cleaning progress, Sabbath mode, failsafe, and winterization flags |
| [Wolf ovens](docs/reference.md#ovens) | A climate entity for each cavity, temperature setpoints and readings, cooking modes, remote start, interior lights, meat probes, preheat status, cooking and kitchen timers, broil level, and Gourmet program status |
| [Wolf induction ranges](docs/reference.md#induction-ranges) | Oven features. Some models also provide read-only sensors for cooktop and lock status, pan detection, and per-zone on/off, heat, bridge, and power level |
| [Cove dishwashers](docs/reference.md#dishwashers) | Cycle and mode selection, remote start and cancel, delayed start, wash options, cycle status and end time, door status, rinse aid, and softener salt |

Every appliance also includes an **Active faults** diagnostic sensor (refreshed every 30 minutes, and shortly after fault alerts or **Service required** changes, while Home Assistant polling is enabled) and an **Appliance event** entity for alerts, plus a **Wi-Fi signal** sensor when the appliance reports signal strength.

Temperatures are shown and controlled in your preferred Home Assistant unit. Setpoints set from Home Assistant are rounded to whole degrees Fahrenheit.

**Appliances that will not appear:** Models that [cannot connect to Sub-Zero's cloud](https://www.subzero-wolf.com/assistance/answers/multi-brand/sub-zero-group-owners-app-cannot-find-appliance) (including Wolf convection steam ovens, speed ovens, microwaves, and standalone cooktops) cannot be added to Home Assistant.

## Setup

### Requirements

- Home Assistant **2026.8.0 or newer**
- A **Sub-Zero Group Owner account** (available in [Canada, Mexico, and the United States](https://www.subzero-wolf.com/assistance/answers/multi-brand/sub-zero-group-owner-s-app-location-availability)) with your appliances already connected to Wi-Fi

<!-- ha-marketplace:exclude-start -->
### Install

[![Open this repository in the Marketplace or HACS](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=orienw&repository=ha-subzero&category=integration)

This integration is listed in the default Home Assistant Marketplace and HACS catalog, so no custom repository is needed. On Home Assistant 2026.11 or newer, open **Settings → Marketplace**, search for **Sub-Zero**, and install it. On earlier versions, open **HACS**, search for **Sub-Zero**, and download it.

**Manual installation:** Copy `custom_components/subzero` into your Home Assistant `custom_components` folder and restart Home Assistant.
<!-- ha-marketplace:exclude-end -->

### Add the integration

1. Once installed (and after restarting Home Assistant if prompted), go to **Settings → Devices & services → Add integration → Sub-Zero**.
2. Sign in with your Sub-Zero account email and password, then select the appliances you want to add.

**Sign-in and security:** Your password is used only to sign in and is never saved. Home Assistant stores renewable account tokens, so protect any backups that contain them. Sub-Zero ends each sign-in after 90 days, at which point Home Assistant will ask you to sign in again. You can also use **Reconfigure** to sign in before you see a prompt. If multi-factor authentication is enabled on your account, setup supports text-message codes, phone calls, and image character prompts. External sign-in providers and other verification methods are not supported.

## Configuration

To check your last sign-in date or sign in again, go to **Settings → Devices & services → Sub-Zero**, open the menu for your account, and select **Reconfigure**. When available, the form shows the date in Home Assistant's time zone. Sign in with the same account to keep your appliance selection, entities, and settings.

Open **Configure** on the Sub-Zero integration to choose which appliances to monitor and how to receive updates.

<img src="docs/images/configure.png" alt="Sub-Zero Configure dialog with appliance selection, Firebase alerts, and state check interval" width="480">

- Under **Appliances**, select the appliances you want to monitor. If Sub-Zero omits a saved appliance from your account list, Home Assistant keeps it selected and marks it **(not listed on account)**. Leave it checked if you expect it to return, or uncheck it to remove it from Home Assistant.
- **Firebase appliance alerts** are off by default. Turn them on for a second way to receive alerts if live updates are interrupted. They work with your existing alert automations and leave notifications from the Sub-Zero Group Owner's App unchanged.
- **State check interval** defaults to **No periodic checks** because updates normally arrive live. To catch missed updates and detect offline appliances sooner, choose an interval of 1, 2, 5, or 10 minutes. While live updates are unavailable or waiting to start for a reachable appliance, the integration checks it every minute regardless of this setting.

You can also choose **Delete** on an appliance's device page. Deleting or deselecting an appliance removes its Home Assistant device, entities, and alert subscriptions. It does not remove the appliance from your Sub-Zero account. You can add it back in **Configure** as long as Sub-Zero lists it.

If you turn off Home Assistant's built-in **Enable polling for updates** system option for this integration, scheduled state checks (including automatic one-minute checks while live updates are unavailable), alert follow-up reads, and automatic **Active faults** refreshes are all paused.

## Using the controls

Several appliances enforce safety interlocks or require a specific mode before Home Assistant can change a setting:

- **Refrigerators and freezers:** Temperature sensors show configured setpoints; display temperatures appear only if the appliance reports them. Turn off **Max ice** before changing the freezer setpoint. Switch **Crisper temperature mode** to **Manual** before adjusting the crisper setpoint.
- **Dedicated ice makers:** Use the **Sub-Zero: Schedule ice delay** action to pause ice production for 1 to 12 hours, starting immediately or within the next 24 hours, with an option to repeat daily. Press **End current ice delay** to resume production while keeping a repeating schedule, or **Cancel ice delay schedule** to remove the schedule.
- **Wolf ovens:** Turn on **Remote Ready** at the oven before each remote start; opening the door cancels it. Choose the cooking mode and temperature in Home Assistant (including on newer E series and M series ovens) and press **Start oven**. On older E series and M series ovens, set the mode and temperature at the oven first, then press **Start oven**. Broil, Convection broil, Proof, Self clean, and Gourmet must be started at the oven. See [Wolf's Remote Ready guide](https://www.subzero-wolf.com/assistance/answers/wolf/m-series-oven/sub-zero-group-owners-app---set-up-remote-access).
- **Cove dishwashers:** Choose the wash cycle and options, hold **ENTER** for five seconds, and close the door within four seconds when prompted to enable **Remote Ready**; opening the door cancels it. Selecting a cycle does not start the wash; press **Start wash cycle** to begin. Cycle and mode can only be changed while the dishwasher is idle or waiting to start. See [Cove's Remote Ready guide](https://www.subzero-wolf.com/assistance/answers/cove/dishwasher/cove-dishwasher-remote-ready-feature).

See the [reference guide](docs/reference.md) for temperature ranges, timers, probes, and model-specific details.

## Automations and alerts

### Reacting to appliance alerts

Each appliance has an **Appliance event** entity. It receives alerts through live updates, including the notification history that full updates carry, even with Firebase turned off.

To get a phone notification when the oven finishes self-cleaning, create an automation in **Settings → Automations & scenes**.

1. Under **When**, select **Add trigger** and choose your oven's **Appliance event** entity as the target.
2. Choose [**Event received**](https://www.home-assistant.io/triggers/event.received/). Under **Event type**, select **Oven self-clean complete**.
3. Under **Then do**, add your phone's notification action, enter a message, and save.

The picker lists alerts for all appliance types. For a dishwasher, choose **Wash cycle complete**. For a refrigerator, try **Water filter expired**. **Event received** catches each occurrence, even if the same alert type arrives twice in a row.

Here is the self-clean example in YAML. Replace the entity IDs and [phone notification action](https://companion.home-assistant.io/docs/notifications/notifications-basic/) in these examples with your own.

```yaml
alias: Notify when oven self-clean finishes
triggers:
  - trigger: event.received
    target:
      entity_id: event.oven_appliance_event
    options:
      event_type:
        - oven_self_clean_complete
actions:
  - action: notify.mobile_app_your_phone
    data:
      message: The oven has finished its self-clean cycle.
```

For [all event types and a double oven preheat example](docs/reference.md#events-and-firebase-alerts), see the reference guide. For fault details, trigger on changes to **Active faults**. The appliance alert can arrive before the updated fault list.

### When to enable Firebase appliance alerts

If you rely on timely alerts for timers, preheating, or finished wash cycles, enable **Firebase appliance alerts** in **Configure**. It can deliver an alert while the live connection is down. Without it, those alerts wait until live updates return. Home Assistant suppresses duplicate alerts automatically. Sensor readings still come from live updates and status reads.

**Service required**, **Appliance fault**, and **Feedback request** alerts arrive only through live updates or notification history.

### Confirming state before sending reminders

A door alert can arrive after someone has already closed the door. This automation runs **Sub-Zero: Read appliance status** before checking the door sensor, so it sends a reminder only if the refrigerator door is still open.

```yaml
alias: Remind me if the refrigerator door is still open
triggers:
  - trigger: event.received
    target:
      entity_id: event.fridge_appliance_event
    options:
      event_type:
        - refrigerator_door_ajar
actions:
  - action: subzero.read_status
    data:
      device_id: "{{ device_id(trigger.entity_id) }}"
  - condition: state
    entity_id: binary_sensor.fridge_refrigerator_door
    state: "on"
  - action: notify.mobile_app_your_phone
    data:
      message: The refrigerator door is still open.
```

Choose the event and door sensor from the same appliance. The template looks up the device ID from the triggering entity. For a reminder after a delay you choose, trigger on the door binary sensor staying open for that long and use the same actions.

The [status read](docs/reference.md#subzeroread_status) waits for Home Assistant to publish the updated state. If the read fails, the automation stops before sending a reminder.

## Troubleshooting

### Common issues

- **An appliance is unavailable or its state looks stale:** Check whether the appliance is online in the Sub-Zero Group Owner's App. When Sub-Zero reports an appliance offline, its readings become unavailable and the integration retries automatically. If the live connection drops, readings stay available for up to two minutes unless refreshed by a status read or full live update. With Home Assistant polling enabled, automatic one-minute checks keep reachable appliances available, though brief changes between checks can be missed. Run **Sub-Zero: Read appliance status** to request fresh state. You can also enable the disabled **State confirmed** diagnostic sensor to see when state was last confirmed.
- **A control is unavailable or refuses changes:** Check the appliance interlocks under "Using the controls" above, such as **Remote Ready** on ovens and dishwashers, **Max ice** on freezers, and **Manual** crisper temperature mode. While live updates are not established for an appliance, controls also read status first and refuse changes if that read fails.
- **An appliance is missing:** Check the [list of supported appliances](#what-it-supports) and confirm your appliance is connected to Sub-Zero's cloud. If it shows **Finish setup** in the Sub-Zero Group Owner's App, complete setup there first. Open **Configure** and make sure the appliance is selected.
- **Repair says "Firebase appliance alerts aren't working":** This appears after three consecutive failures. Firebase alerts use a separate channel from regular appliance updates, and the repair clears automatically once alerts succeed again. To stop trying, turn off **Firebase appliance alerts** in **Configure**.
- **Home Assistant asks you to sign in again:** Follow the prompt or select **Reconfigure** from your account menu under **Settings → Devices & services → Sub-Zero**. Sign in with the same account to restore your appliances and keep your entities and settings. The prompt clears when the integration finishes reloading. Sub-Zero ends each sign-in after 90 days regardless of use, and the prompt can appear sooner if Sub-Zero refuses to renew your sign-in. Home Assistant cannot sign in for you because it does not save your password.

### Reporting a bug

If an appliance stays unavailable or behaves unexpectedly, capture diagnostics in this order before resetting anything:

1. Enable debug logging on the Sub-Zero integration (or for `custom_components.subzero` in your logger configuration), reproduce the problem, and note the time.
2. Download diagnostics from the integration or device page **before** requesting a status read, opening the Sub-Zero app, or reloading the integration.
3. Run **Sub-Zero: Read appliance status**, check whether the appliance is online in the Sub-Zero Group Owner's App, and save the debug logs.

Diagnostics omit account credentials, appliance names, serial numbers, and network identifiers. Debug logs include appliance updates and status-read results, so review them for private information before sharing. See [diagnostics](docs/reference.md#diagnostics) for what each diagnostic field records.

[Open an issue](https://github.com/orienw/ha-subzero/issues) with your Home Assistant version, integration version, appliance model, steps to reproduce, diagnostics, and relevant logs. Mention whether **Read appliance status** corrected the state and whether the same action works in the Sub-Zero app.

## Further reading

The [technical reference](docs/reference.md) documents detailed appliance behavior, all event types, diagnostics, state recovery, and command confirmation. Because this integration relies on Sub-Zero's cloud service, cloud changes can affect functionality.
<!-- ha-marketplace:exclude-start -->

### Development

To run the test suite and linter locally (Python 3.14):

```sh
python -m venv .venv
.venv/bin/pip install -r requirements-test.txt pytest-homeassistant
.venv/bin/pytest
.venv/bin/ruff check .
.venv/bin/ruff format --check .
```
<!-- ha-marketplace:exclude-end -->
