# OSDP for Home Assistant

A custom integration that turns Home Assistant into an
[OSDP](https://www.securityindustry.org/industry-standards/open-supervised-device-protocol/)
control panel. It talks to OSDP card readers over an RS-485 adapter (via
[libosdp](https://github.com/goToMain/libosdp)), so card scans and key presses
can drive automations and readers can show the result with their LED, buzzer
and outputs.

## Installation

Requires Home Assistant 2026.8 or newer.

1. In HACS, add this repository as a custom repository (category *Integration*)
   and install **OSDP**. Alternatively, copy `custom_components/osdp` into your
   Home Assistant `config/custom_components` directory.
2. Restart Home Assistant.
3. Go to **Settings → Devices & services → Add integration → OSDP**.

## Setup

**Controller (one per RS-485 bus):** pick the serial adapter and the baud rate the
readers use. Paths under `/dev/serial/by-id/` are listed first: unlike
`/dev/ttyUSB0`, they don't change after a reboot. You can also type a path. To
change the port or baud rate later, use **Reconfigure** on the integration entry.

**Readers and cards:** open **Configure** on the integration entry. Cards are
covered in [Card list](#card-list); for readers:

- **Add a reader:** the reader's OSDP address (0–126), a name, and optionally a
  Secure Channel key (SCBK, 32 hex characters), typed in or generated. With a
  key set, communication is encrypted and the secure channel is enforced (see
  [Secure channel keys](#secure-channel-keys)).
  You can also link it to a **door** (a lock, cover or switch entity) and pick
  its **card number format** (see below).
- **Edit a reader:** rename it, change or clear its key, door or card number format.
- **Remove readers:** pick one or more. You can also delete a reader from its device page.

### Secure channel keys

Each reader can use its own Secure Channel key (SCBK). When adding or editing
a reader you can type one in, or tick **Generate a new random key**. Tick
**Install the key on the reader** to have Home Assistant send it to the reader
(OSDP `osdp_KEYSET`):

- **New reader** (no key yet): put the reader in *install mode* first, so it
  accepts the factory default key SCBK-D (see the reader's manual). Home
  Assistant connects on SCBK-D, installs the new key and then switches to it.
  From then on the secure channel is enforced. If the reader wasn't in install
  mode, it keeps working without encryption and the key stays pending: put it
  in install mode and reload the integration to try again.
- **Reader that already has a key**: it must be online with the secure channel
  active. The key is changed right away; if the reader refuses, the old key
  is kept.

Leave **Install the key on the reader** unticked when the reader was given the
key some other way (e.g. a vendor tool); Home Assistant then only stores it.
To see a generated key, open the reader with **Edit a reader**.

### Card number formats

Each reader turns the bits it reads from a card into a card number (the tag ID)
using its own format:

| Format | Example | Use when |
| --- | --- | --- |
| Decimal (default) | `77705923` | All card bits as one number. Matches most readers that send a 32-bit UID. |
| Decimal, byte order reversed | `3283263748` | The number printed on the card or shown by another reader is the UID read LSB first (common with MIFARE). |
| Hexadecimal | `04A1B2C3` | You want the UID in hex, as phone NFC apps show it. |
| Hexadecimal, byte order reversed | `C3B2A104` | Hex UID with the bytes the other way round. |
| Wiegand facility code and card number | `123:4567` | Wiegand cards with the facility code and card number printed on them (26-bit H10301, 34-bit H10306, 35-bit Corporate 1000, 37-bit H10304). Other lengths fall back to Decimal. |
| Wiegand card number only | `4567` | As above, but without the facility code. |

Cards sent by the reader as text (ASCII) are used as they are. Changing a
reader's format changes the IDs of cards already in the card list or
registered as tags.

Changes apply immediately; there's no need to restart Home Assistant.

### Card list

Each controller keeps a list of the cards that are allowed in. Manage it from
**Configure** on the integration entry:

- **Add a card:** present the card to any reader, then open **Add a card**: the
  unknown cards presented recently are listed under *Card number* with the
  reader and time, so you can pick it instead of typing the number. Give it a
  name (who it belongs to) and, optionally, the **readers** it may be used on;
  leave that empty to allow it everywhere, including readers added later.
- **Edit a card:** rename it, change its number or the readers it is allowed on.
- **Remove cards:** pick one or more.

Changes to the card list take effect at once without restarting the bus.

Every card read then carries an access decision: **granted** if the card is in
the list and allowed on that reader, **denied** otherwise. Use it in
automations through the reader's device triggers **Access granted** and
**Access denied**, or the `access` and `card_name` attributes of the reader's
card event entity. The integration itself doesn't open anything: what happens
on *granted* (open the door, green LED, …) is up to your automation.

## What you get

Per reader:

| Entity | Description |
| --- | --- |
| `event.<reader>_card` | Fires `card_read` with the attributes `tag_id`, `access` (`granted` or `denied`, see [Card list](#card-list)), `card_name` (the card's name in the list, if any) and `door` (linked door entity, if any). |
| `event.<reader>_keypad` | Fires `keypress` with the `keys` attribute (`*` and `#` included) and `door`. Disabled by default; enable it for readers with a keypad. |
| `binary_sensor.<reader>_online` | Whether the reader answers polls. |
| `binary_sensor.<reader>_secure_channel` | Whether the encrypted Secure Channel is active. |

Vendor, model, serial number and firmware version reported by the reader are
shown on its device page once it comes online.

Per controller: `binary_sensor.<controller>_serial_connection` (adapter present)
and `sensor.<controller>_readers_online`. If the adapter is unplugged, the
integration keeps retrying and resumes on its own when it comes back.

Card scans are also passed to Home Assistant's **Tags**, so *Tag scanned*
triggers work. Each reader has the device triggers *Access granted*, *Access
denied*, *Tag scanned* (any card) and *Key pressed*; the `osdp_event` bus event
(with `tag_id`, `access` and `card_name`) is still available.

## Actions

| Action | Use |
| --- | --- |
| `osdp.set_led` | Set the LED color, steady or blinking; with `duration` it returns to the previous state afterwards. |
| `osdp.beep` | Sound the buzzer (`on_time`, `off_time`, `repeat`). |
| `osdp.set_output` | Switch a reader output (e.g. a door strike), optionally for a `duration`. |

`duration` can be up to 6553.5 s; blink and beep on/off times are limited to 25.5 s by the protocol encoding.

Example: open the door for cards in the card list. In the automation editor
this is two automations with the reader's *Access granted* and *Access denied*
device triggers; in YAML:

```yaml
automation:
  - alias: Front door access granted
    triggers:
      - trigger: device
        domain: osdp
        device_id: <front door reader device id>
        type: access_granted
    actions:
      - action: osdp.set_led
        data: { device_id: "{{ trigger.event.data.device_id }}", color: green, duration: 3 }
      - action: lock.unlock
        target: { entity_id: lock.front_door }
  - alias: Front door access denied
    triggers:
      - trigger: device
        domain: osdp
        device_id: <front door reader device id>
        type: access_denied
    actions:
      - action: osdp.set_led
        data: { device_id: "{{ trigger.event.data.device_id }}", color: red, duration: 2 }
      - action: osdp.beep
        data: { device_id: "{{ trigger.event.data.device_id }}", repeat: 3, on_time: 200, off_time: 200 }
```

Instead of `lock.front_door`, `{{ trigger.event.data.door }}` is the door
linked to the reader, and `{{ trigger.event.data.card_name }}` says whose card
it was (e.g. for a notification).

## Troubleshooting

- Enable debug logging for `custom_components.osdp` to see every reader event,
  and for `osdp` to see libosdp's own protocol log. Reload the integration after
  changing the `osdp` level; libosdp reads it when the bus starts.
- **Download diagnostics** from the integration entry shows port state, online
  readers and reported identities, with keys redacted.

## Development

```bash
pip install -r requirements_test.txt
pytest
```

## License

MIT, see [LICENSE](LICENSE).
