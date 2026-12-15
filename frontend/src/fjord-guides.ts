import { t } from "./i18n";

// Context for reported app IDs only. The integration never infers an installation
// or a provider action from these descriptions.
export function fjordGuide(id: string) {
  switch (id) {
    case "fjordseed":
      return [
        t(
          "FjordHub has its own download queue. Your MediaSeed queue stays in MediaHub.",
        ),
        t(
          "In FjordSeed, check the selected FjordVPN connection, client status and free space in the download folder before adding a file.",
        ),
        t(
          "Find the job in the queue before retrying. Check the client connection separately if the job is paused.",
        ),
      ];
    case "fjordvpn":
      return [
        t("Connect apps to a VPN profile on this FjordHub."),
        t(
          "Choose the profile, then check its exit address, latest handshake, relay and port status in FjordVPN.",
        ),
        t(
          "Check the connected apps before stopping a profile. A download can lose its connection until the profile is running again.",
        ),
      ];
    case "fjorddrop":
      return [
        t("Send a file or share a temporary link."),
        t(
          "Choose the transfer method on both devices. Select the file and check the size and expiry before copying a share link.",
        ),
        t(
          "If a transfer stops, check the receiving device and the progress for that file. Wait for transfers to finish before updating.",
        ),
      ];
    case "fjordflix":
      return [
        t("Browse this server’s films and continue playback."),
        t(
          "Choose a library folder and check scan progress. For playback, select a film, audio and subtitles in FjordFlix.",
        ),
        t(
          "If playback stalls, check direct play and transcoding support on the device. The gallery below depends on your token permissions.",
        ),
      ];
    case "fjordcasino":
      return [
        t("Play with virtual coins that have no cash value."),
        t(
          "Read the rules and check the stake and balance before starting a round.",
        ),
        t(
          "If the response is delayed, check the last round and balance before making another move.",
        ),
      ];
    case "fjord3d":
      return [
        t("Store models and preview them in the browser."),
        t(
          "Start with a small STL file. Check its dimensions and units in the viewer before preparing a print.",
        ),
        t(
          "If the preview is missing, check import status and file format. Keep the original file until the model opens.",
        ),
      ];
    case "fjordbudget":
      return [
        t("Manage accounts, monthly budgets and booked transactions."),
        t(
          "Choose an account, period and currency. Check a small test entry against the opening balance.",
        ),
        t(
          "Before importing, compare dates and amounts with existing entries to avoid duplicates.",
        ),
      ];
    case "fjordlens":
      return [
        t("Browse the photos that FjordLens has indexed."),
        t(
          "Check access to the photo folder, then follow indexing and analysis separately.",
        ),
        t(
          "If photos are missing, check folder visibility and pending work. Review the effect on originals before deleting.",
        ),
      ];
    case "fjordmail":
      return [
        t("Read mail and manage drafts on your mail server."),
        t(
          "Check the incoming and outgoing connections separately and look at the last sync before treating an inbox as empty.",
        ),
        t(
          "Confirm recipients and attachments in FjordMail. If sending is delayed, check the outgoing queue before retrying.",
        ),
      ];
    case "fjordparcel":
      return [
        t("Follow parcels and carrier updates."),
        t(
          "Enter the tracking number and check the suggested carrier and the latest event.",
        ),
        t(
          "An estimated time can change. Check the carrier’s latest scan before marking a parcel as delivered.",
        ),
      ];
    case "orbitmap":
      return [
        t("Organize projects, ideas and tasks."),
        t(
          "Choose a project, add a task and check its status on the board and roadmap.",
        ),
        t(
          "If another user changed the card, open it again and compare the latest state before saving.",
        ),
      ];
    case "urban-explorer":
      return [
        t("Save places and choose who can see them."),
        t(
          "Choose a position on the map. Review photos and visibility before sharing a pin or category.",
        ),
        t(
          "If the map is empty, check the map source and network connection before moving a saved place.",
        ),
      ];
    default:
      return null;
  }
}
