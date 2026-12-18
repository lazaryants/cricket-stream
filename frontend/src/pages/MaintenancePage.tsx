import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link, Navigate } from "react-router";
import {
  Alert, Box, Button, Card, Chip, CircularProgress, Container, Dialog, DialogActions,
  DialogContent, DialogTitle, Divider, FormControlLabel, IconButton, LinearProgress,
  MenuItem, Stack, Switch, TextField, Tooltip, Typography,
} from "@mui/material";
import ArrowBack from "@mui/icons-material/ArrowBack";
import Refresh from "@mui/icons-material/Refresh";
import DeleteOutline from "@mui/icons-material/Delete";
import { useAuth } from "../auth/useAuth";
import { useI18n } from "../i18n/useI18n";
import { LanguageSwitcher } from "../components/LanguageSwitcher";
import {
  cleanLogs, getMaintenance, setRecovery, setRetention,
  type CleanupPlan, type LogPolicy, type StreamPolicy,
} from "../api/maintenance";

const grid = {
  display: "grid", gap: 2, alignItems: "start",
  gridTemplateColumns: { xs: "1fr", md: "repeat(3,minmax(0,1fr))" },
};
const panel = { p: { xs: 2, sm: 3 }, borderRadius: 2 };
const percent = (n: number, total: number) => Math.min(100, n * 100 / total);

function numberField(label: string, value: number, min: number, max: number,
  change: (n: number) => void, disabled = false) {
  return <TextField fullWidth size="small" type="number" label={label}
    disabled={disabled} required value={value || ""}
    onChange={event => change(Number(event.target.value))}
    slotProps={{ htmlInput: { min, max, step: 1 } }} />;
}

export default function MaintenancePage() {
  const { user } = useAuth();
  const { language, t } = useI18n();
  const ru = language === "ru";
  const l = (en: string, russian: string) => ru ? russian : en;
  const admin = user?.role === "admin" || !!user?.is_superuser;
  const { data, isFetching, isError, refetch } = useQuery({
    queryKey: ["maintenance", user?.uuid], queryFn: getMaintenance, enabled: admin,
  });
  const [selected, select] = useState("");
  const [draft, setDraft] = useState<StreamPolicy>();
  const [retention, setLogs] = useState<LogPolicy>();
  const [confirm, setConfirm] = useState<CleanupPlan>();
  const [notice, setNotice] = useState<{ ok: boolean; message: string }>();
  const [saving, setSaving] = useState(false);
  if (!admin) return <Navigate to="/" replace />;

  const stream = data?.streams.find(row => row.uuid === selected) ?? data?.streams[0];
  const policy = draft ?? stream?.policy;
  const logs = retention ?? data?.policy;
  const busy = saving || isFetching;
  const bytes = (value: number) => {
    const index = value >= 2 ** 30 ? 3 : value >= 2 ** 20 ? 2 : value >= 1024 ? 1 : 0;
    const units = ru ? ["Б", "КиБ", "МиБ", "ГиБ"] : ["B", "KiB", "MiB", "GiB"];
    return (value / 1024 ** index).toLocaleString(language, { maximumFractionDigits: 2 }) + " " + units[index];
  };
  const cancel = l("Cancel", "Отмена");
  const save = l("Save", "Сохранить");
  const failed = l("Could not complete the request. Refresh and retry.",
    "Не удалось выполнить запрос. Обновите данные и повторите.");
  async function run(action: () => Promise<string>) {
    setSaving(true);
    setNotice(undefined);
    try {
      const message = await action();
      setNotice({ ok: true, message });
    } catch {
      setNotice({ ok: false, message: failed });
    } finally {
      setConfirm(undefined);
      await refetch();
      setSaving(false);
    }
  }

  return <Container maxWidth="md" sx={{ py: 3 }}>
    <Stack spacing={2.5}>
      <Stack direction="row" spacing={1} sx={{ alignItems: "center", flexWrap: "wrap" }} useFlexGap>
        <IconButton component={Link} to="/" aria-label={t("components.back")}><ArrowBack /></IconButton>
        <Typography variant="h4" sx={{ flex: "1 1 220px", fontSize: { xs: 23, sm: 30 } }}>
          {t("maintenance.title")}
        </Typography>
        {data && <Chip component={Link} clickable to="/components" size="small"
          label={t("common.componentVersions") + " · v" + data.version} />}
        <Tooltip title={t("common.refreshAll")}><span>
          <IconButton disabled={busy} onClick={() => void refetch()}><Refresh /></IconButton>
        </span></Tooltip>
        <LanguageSwitcher />
      </Stack>
      {isError && <Alert severity="error">{failed}</Alert>}
      {notice && <Alert severity={notice.ok ? "success" : "error"}
        onClose={() => setNotice(undefined)}>{notice.message}</Alert>}
      {!data && isFetching && <CircularProgress />}
      {data && logs && <>
        <Card variant="outlined" sx={panel}>
          <Box sx={{ ...grid, gridTemplateColumns: { xs: "1fr", sm: "repeat(3,1fr)" } }}>
            <Box>
              <Typography color="text.secondary">{l("Free disk space", "Свободно на диске")}</Typography>
              <Typography variant="h5">{bytes(data.disk.free)}</Typography>
              <LinearProgress variant="determinate" value={percent(data.disk.used, data.disk.total)}
                sx={{ my: 1 }} />
              <Typography variant="body2">{l("Used", "Занято")} {bytes(data.disk.used)} / {bytes(data.disk.total)}</Typography>
            </Box>
            <Box>
              <Typography color="text.secondary">{l("Session logs", "Журналы сессий")}</Typography>
              <Typography variant="h5">{bytes(data.logs.size)}</Typography>
              <LinearProgress variant="determinate" color="warning"
                value={percent(data.logs.size, data.policy.total_mib * 2 ** 20)} sx={{ my: 1 }} />
              <Typography variant="body2">{l("Files", "Файлов")} {data.logs.files} · {l("Protected", "Защищено")} {data.logs.protected}</Typography>
            </Box>
            <Box>
              <Typography color="text.secondary">PostgreSQL</Typography>
              <Typography variant="h5">{bytes(data.database)}</Typography>
              <Typography variant="body2" sx={{ mt: 2 }}>{l("Sessions", "Сессий")} {data.sessions}</Typography>
            </Box>
          </Box>
        </Card>
        <Card variant="outlined" sx={panel}>
          <Stack spacing={2.5} component="form" onSubmit={event => {
            event.preventDefault();
            void run(async () => {
              await setRetention(logs);
              setLogs(undefined);
              return l("Retention saved", "Настройки хранения сохранены");
            });
          }}>
            <Typography variant="h6">{l("Log retention", "Хранение журналов")}</Typography>
            <Box sx={grid}>
              {numberField(l("Days", "Срок, дней"), logs.days, 1, 3650, days => setLogs({ ...logs, days }))}
              {numberField(l("File size, MiB", "Размер файла, МиБ"), logs.file_mib, 1, 1024,
                file_mib => setLogs({ ...logs, file_mib }))}
              {numberField(l("Total limit, MiB", "Общий лимит, МиБ"), logs.total_mib, Math.max(2, 2 * logs.file_mib), 102400,
                total_mib => setLogs({ ...logs, total_mib }))}
            </Box>
            <Typography variant="body2" color="text.secondary">
              {l("Each session keeps the current file and one previous file. Daily and size-triggered cleanup removes expired logs first, then the oldest inactive files over the limit. Active sessions are protected.",
                "Для каждой сессии храним текущий и предыдущий файлы. Ежедневно и при росте архива удаляем просроченные журналы, затем самые старые сверх лимита. Активные сессии защищены.")}
            </Typography>
            {logs.total_mib < logs.file_mib * 2 && <Alert severity="warning">
              {l("The limit must fit two files.", "Общий лимит должен вмещать два файла.")}
            </Alert>}
            <Stack direction="row" sx={{ justifyContent:"space-between", alignItems:"center", flexWrap:"wrap", gap:1 }}>
              <Button variant="contained" type="submit" disabled={!retention || busy}>{save}</Button>
              <Button color="warning" startIcon={<DeleteOutline />}
                disabled={!!retention || busy || !data.logs.selected || isError}
                onClick={() => setConfirm(data.logs)}>
                {l("Clean up", "Очистить")} · {data.logs.selected} ({bytes(data.logs.selected_bytes)})
              </Button>
            </Stack>
          </Stack>
        </Card>
        {stream && policy && <Card variant="outlined" sx={panel}>
          <Stack spacing={2.5} component="form" onSubmit={event => {
            event.preventDefault();
            void run(async () => {
              await setRecovery(stream.uuid, policy);
              setDraft(undefined);
              return l("Stream settings saved", "Настройки потока сохранены");
            });
          }}>
            <Typography variant="h6">{l("Stream recovery", "Восстановление потока")}</Typography>
            <Stack direction={{ xs: "column", sm: "row" }} spacing={2} sx={{ alignItems: { sm: "center" } }}>
              <TextField select size="small" fullWidth label={l("Stream", "Поток")} disabled={busy || !!draft}
                value={stream.uuid} onChange={e => select(e.target.value)}>
                {data.streams.map(s => <MenuItem key={s.uuid} value={s.uuid}>#{s.id} · {s.name}</MenuItem>)}
              </TextField>
              <Chip label={t(`status.${stream.status}`) + " · " + l("Retries", "Повторов") + " " + stream.retries} />
            </Stack>
            <Stack direction={{ xs: "column", sm: "row" }} sx={{ gap:1 }}>
              <FormControlLabel label={l("Automatic restart", "Автоперезапуск")}
                control={<Switch checked={policy.enabled} onChange={(_, enabled) => setDraft({ ...policy, enabled })} />} />
              <FormControlLabel label={l("Unlimited retries", "Без ограничения попыток")}
                control={<Switch disabled={!policy.enabled} checked={policy.unlimited}
                  onChange={(_, unlimited) => setDraft({ ...policy, unlimited })} />} />
            </Stack>
            <Box sx={grid}>
              {numberField(l("Retries", "Попыток подряд"), policy.attempts, 1, 1000,
                attempts => setDraft({ ...policy, attempts }), !policy.enabled || policy.unlimited)}
              {numberField(l("Max delay, s", "Макс. задержка, с"), policy.delay_seconds, 5, 3600,
                delay_seconds => setDraft({ ...policy, delay_seconds }), !policy.enabled)}
              {numberField(l("Stable before reset, s", "Сброс при стабильной работе, с"), policy.reset_seconds, 10, 86400,
                reset_seconds => setDraft({ ...policy, reset_seconds }), !policy.enabled)}
            </Box>
            <Divider />
            <Box>
              <FormControlLabel label={l("Verbose diagnostics", "Расширенная диагностика")}
                control={<Switch checked={policy.verbose} onChange={(_, verbose) => setDraft({ ...policy, verbose })} />} />
              <Typography variant="body2" color="text.secondary">
                {l("Verbose mode records each message. Use briefly, as it increases disk writes.",
                  "В этом режиме записывается каждое сообщение. Включайте ненадолго из-за нагрузки на диск.")}
              </Typography>
            </Box>
            <Stack direction="row" spacing={1}>
              <Button variant="contained" type="submit" disabled={!draft || busy || !policy.attempts || !policy.reset_seconds || !policy.delay_seconds}>{save}</Button>
              {draft && <Button disabled={busy} onClick={() => setDraft(undefined)}>{cancel}</Button>}
            </Stack>
          </Stack>
        </Card>}
      </>}
    </Stack>
    <Dialog open={!!confirm} onClose={() => !saving && setConfirm(undefined)}>
      <DialogTitle>{l("Permanently remove logs?", "Удалить журналы безвозвратно?")}</DialogTitle>
      <DialogContent>
        {l("Files", "Файлов")} {confirm?.selected} · {bytes(confirm?.selected_bytes ?? 0)}.{" "}
        {l("Session history in PostgreSQL will be kept.", "История сессий в PostgreSQL сохранится.")}
      </DialogContent>
      <DialogActions>
        <Button disabled={saving} onClick={() => setConfirm(undefined)}>{cancel}</Button>
        <Button disabled={saving} color="error" onClick={() => confirm && void run(async () => {
          const result = await cleanLogs(confirm);
          return l("Files deleted", "Удалено файлов") + " " + result.selected + " · " + bytes(result.selected_bytes);
        })}>{l("Delete", "Удалить")}</Button>
      </DialogActions>
    </Dialog>
  </Container>;
}
