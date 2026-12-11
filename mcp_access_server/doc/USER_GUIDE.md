# MCP Access Server: user guide

For Odoo 18, Community and Enterprise.

MCP Access Server lets your staff use Claude and ChatGPT with your Odoo data. Each person signs in as themselves and sees only what their team is allowed to see. An AI app cannot change anything by itself: every change waits until the person confirms it in Odoo, or a manager approves it.

Contents:

1. [How it works](#1-how-it-works)
2. [Install and switch on](#2-install-and-switch-on)
3. [Set up access groups](#3-set-up-access-groups)
4. [Departments (optional add-on)](#4-departments-optional-add-on)
5. [Approve AI apps](#5-approve-ai-apps)
6. [Connect an AI app (for staff)](#6-connect-an-ai-app-for-staff)
7. [Changes: confirm or approve](#7-changes-confirm-or-approve)
8. [Request log and limits](#8-request-log-and-limits)
9. [What the AI can and cannot do](#9-what-the-ai-can-and-cannot-do)
10. [Questions and problems](#10-questions-and-problems)

---

## 1. How it works

1. A person adds your Odoo's MCP address to their AI app.
2. They sign in with their Odoo login (Sign in with Odoo, OAuth).
3. Odoo finds that person's **MCP access groups**. The AI app sees only the tools, models and fields those groups allow. Everything else does not exist for it.
4. Every request runs as that person. Odoo's own access rights and record rules still apply, so a group can never give more than Odoo already allows.
5. Reads are answered at once. A change (new record, update, note) is held as a **pending change** until the person confirms it in Odoo.
6. Every request is written to the **request log**, including refused ones.

Everything runs inside Odoo. There is no separate service, and the module does not use Odoo AI credits: the AI runs in the Claude or ChatGPT plan your staff already have.

## 2. Install and switch on

1. Install **MCP Access Server** from Apps. Install **MCP Access Server - Departments** too if you want access by department (needs the Employees app).
2. Go to **MCP Server ‣ Configuration ‣ Settings** and tick **Enable MCP Server**.
3. Copy the **Server address**. It is your Odoo address followed by `/mcp-access`, for example `https://odoo.example.com/mcp-access`.

Your Odoo must be reachable over **HTTPS** from the internet for Claude and ChatGPT, because they connect from their own servers.

Settings you can change:

| Setting | Default | What it does |
|---|---|---|
| Sign in with Odoo (OAuth) | On | Lets Claude and ChatGPT users sign in with their Odoo login. |
| Max records per request | 100 | The most records one request returns. |
| Requests per minute per user | 60 | Requests above this are refused for the rest of the minute. |
| Pending changes expire after (hours) | 24 | A change nobody confirms or approves in time is dropped. |
| Keep logs (months) | 12 | Older log entries are removed automatically. |

## 3. Set up access groups

A person gets MCP access **only** through an access group. A person in no group gets no tools and no data.

Go to **MCP Server ‣ Access ‣ Access Groups**. On a new database you will find five example groups: Sales Team, Accounts, Warehouse, Purchase and Management. Change them or create your own.

In a group you set:

- **Members**: the Odoo users in the group. With the Departments add-on, a department can add its employees automatically.
- **Data scope**:
  - *Own records*: only records that belong to the person, for example their own quotations. Which field says who owns a record is set in **Model Settings** (for example *Salesperson* on sales orders).
  - *Own department* (Departments add-on): records of the person's department.
  - *All records*: everything the person may see in Odoo.
- **Model Access**: the models the group may use, one line each:
  - **Hidden fields**: fields the AI never sees. It cannot read, search, sort or group on them, and cannot get them through the name of a linked record. The Warehouse example hides all prices.
  - **Read** is always ticked: listing a model is what lets members read it. To stop reading a model, remove its line.
  - **Create**, **Update**, **Post note**: what changes members may ask for on that model.
  - **Add models of an app** (button above the list): choose an app, for example Sales, and Odoo offers that app's own models (sale.order, sale.order.line…). Untick what the group should not use and click **Add to group**. Models the app only extends, such as invoices or contacts, are never added this way: add them separately if needed. New lines can only be read until you tick Create, Update or Post note.
- **Allowed tools**: read tools, and the change tools *Create record*, *Update record* and *Post note*.
- **Allowed AI apps**: limits which approved AI apps (signed in with OAuth) may use this group. Empty means all approved apps.
- **Only for company**: in a multi-company database, limits the group to one company.
- **Manager approval** and **Approvers**: see [section 7](#7-changes-confirm-or-approve).

**If a person is in several groups:** access adds up (models, tools and records of all their groups). Two rules stay strict: a field is hidden if *any* of their groups hides it, and a change needs manager approval if *any* of their groups requires it.

**Model Settings** (**MCP Server ‣ Access ‣ Model Settings**) holds the owner field of each model, for *Own records*. Common models are filled in already. A model without an owner field is shared: *Own records* shows all its records the person may see in Odoo.

## 4. Departments (optional add-on)

With **MCP Access Server - Departments** installed, go to **MCP Server ‣ Access ‣ Departments**.

1. For each department, choose an **MCP access group**. The department's employees who have an Odoo user become members of that group. Moving an employee to another department moves their access too.
2. Link the department to its **sales teams and warehouses**. With the data scope *Own department*, a person sees records of those teams and warehouses, and records owned by colleagues in the same department.
3. **Sync from Employees** refreshes all memberships at once.

A person with no department in a group with *Own department* scope sees only their own records.

## 5. Approve AI apps

Claude and ChatGPT register themselves the first time someone connects. A new app waits as *Waiting for approval*, and nobody can sign in with it until an administrator approves it under **MCP Server ‣ Connections ‣ AI Apps**. The form of each app also lists who signed in with it, with a **Disconnect** button per person.

- **Approve** lets your users sign in with the app.
- **Block** stops the app and ends every sign-in made with it at once.

## 6. Connect an AI app (for staff)

You need an Odoo user that is a member of an MCP access group. Ask your administrator for the server address.

**Claude** (claude.ai, Claude Desktop, Claude mobile; custom connector)
1. In Claude, open **Customize ‣ Connectors**, click **+**, then **Add custom connector**.
2. Paste the server address exactly as shown in Odoo settings (for example `https://odoo.example.com/mcp-access`, without a slash at the end). Leave the advanced OAuth fields (client ID and secret) empty: Claude identifies itself to Odoo on its own.
3. Click **Connect**. Claude opens an Odoo page: sign in with your Odoo login. The page shows *Verified app address: claude.ai*; click **Allow**.
4. The connector added on claude.ai is also available in Claude Desktop and the Claude mobile app.

The first time anybody connects, the page says *Waiting for approval*: an administrator approves the app **Claude** once under **MCP Server ‣ Connections ‣ AI Apps**, then connect again. On Team and Enterprise plans an owner may have to add the connector for the organization first.

**Claude Code**
1. Run `claude mcp add --transport http odoo https://odoo.example.com/mcp-access`.
2. In Claude Code, run `/mcp`, choose **odoo** and **Authenticate**. Your browser opens the Odoo page: sign in and click **Allow**. The page says you return to an app on *this computer*.

Claude Code belongs to the same AI app **Claude**: approving or blocking Claude covers both.

For Claude to reach Odoo, Odoo must be on a public HTTPS address on port 443 (a server on an internal network or another port cannot be reached by claude.ai).

Behind a reverse proxy or tunnel (nginx, Cloudflare Tunnel), start Odoo with `--proxy-mode`. Without it Odoo announces `http://` addresses: Claude signs in (the log shows *token issued*) but then never calls Odoo.

**ChatGPT** (connector)
1. In ChatGPT, add a connector and paste the server address.
2. Sign in with your Odoo login on the Odoo page and click **Allow**.

The names of these settings in Claude and ChatGPT change from time to time, and some plans need an administrator to allow custom connectors.

## 7. Changes: confirm or approve

The change tools never write directly. When the AI asks to create a record, update one or post a note, Odoo stores a **pending change** and gives the AI a link. The AI shows you that link.

**Confirm your own change**
1. Open the link the AI gives you.
2. Check the table: the old and new value of each field, or the lines of a new record.
3. Click **Confirm and apply**, or **Reject**.

**Manager approval**

If **Manager approval** is ticked on one of your groups, your change waits for an approver instead:
- The approvers are the ones set on the group, or the MCP administrators if none are set.
- Each approver gets an Odoo activity, which opens the change.
- The approver clicks **Approve and apply** or **Reject**.
- Nobody can approve their own change.

**When the change is applied**, Odoo checks it again first:
- It is applied as the person who asked, with their own access rights.
- It fails, with the reason shown on the change, if any of these changed in the meantime:
  - the person's group or access rights;
  - a field's visibility;
  - the record itself.

The old and new values are written to the request log.

A pending change cannot be edited or deleted. If nobody acts before it expires, it is marked *Expired* and nothing is written.

## 8. Request log and limits

**MCP Server ‣ Activity ‣ Request Log** lists every request:
- who made it, with which app, the tool, the model and the records;
- the result (*Done*, *Refused* or *Error*) and the reason.

Nobody can edit or delete a log entry from the screens. Entries older than the retention setting are removed automatically.

The request limit counts requests per person per minute. It holds when Odoo runs with several workers.

## 9. What the AI can and cannot do

The AI can:
- list the models and fields it is allowed to use;
- search, read, count and summarise records;
- ask to create a record (with lines, for example a draft quotation with order lines), update fields, or post an internal note. Each of these waits for confirmation.

In this version the AI cannot:
- delete or archive records;
- change a record's status, for example confirm an order or post an invoice;
- add attachments or print reports;
- undo a change.

Some models are never offered, whatever the group says: technical and settings models, users' security data, and the module's own keys and logs.

## 10. Questions and problems

**The AI says a model or field "does not exist or you have no access to it".**
The model is not in any of your groups, the field is hidden, or Odoo's own rights do not allow it.

**A sign-in from Claude or ChatGPT does not work.**
Check these in order:
1. Odoo is reachable over HTTPS from the internet (not localhost or a private address), and **Settings ‣ MCP Server ‣ Sign in with Odoo (OAuth)** is on.
2. The app is approved under **Connections ‣ AI Apps**. After the first attempt it appears there as *Waiting for approval*; approve it and connect again.
3. The person is in an MCP access group, and the group's *Allowed AI apps* is empty or includes this app.
4. **Activity ‣ Request Log** shows the reason for every refused sign-in.

**A change failed when I confirmed it.**
The reason is shown on the change. Usually the record was edited in the meantime, or the person's access changed. Ask the AI again.

**"Request limit reached".**
The per-minute limit was reached. Wait a minute, or ask your administrator to raise it.
