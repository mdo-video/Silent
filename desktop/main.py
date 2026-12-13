"""Silent PC 3.0 — Flet / Flutter Material 3 desktop."""
import asyncio
import ctypes
import os
import queue
import sys
import tempfile
import time
import shutil
import traceback
from pathlib import Path
import flet as ft
import engine as core

VERSION = "3.0.1"
SEED = "#BCA5F5"
BG = "#171321"
SURFACE = "#252035"
MUTED = "#C3BBD2"
GREEN = "#9EE2B6"
INK = "#F5F1FC"
ORANGE = "#FFD0A0"
I = ft.Icons

def label(text, size=13, color=None, weight=None):
    return ft.Text(text, size=size, color=color, weight=weight)

def panel(*items, padding=16):
    return ft.Container(
        gradient=ft.LinearGradient(begin=ft.alignment.top_left, end=ft.alignment.bottom_right,
                                   colors=["#2D263E", SURFACE]),
        border_radius=24, padding=padding, border=ft.border.all(1, "#40364F"),
        content=ft.Column(list(items), spacing=12, horizontal_alignment=ft.CrossAxisAlignment.STRETCH),
    )

def segment(value, title, icon):
    return ft.Segment(value=value, label=ft.Text(title), icon=ft.Icon(icon))

class Desktop:
    def __init__(self, page, live=True):
        self.page = page
        self.live = live
        self.cfg = core.load_config() if live else {}
        self.ctrl = core.Control()
        self.sender = core.Sender()
        self.devices = []
        self.pending = {}
        self.mode_pending = None
        self.mode_error = ""
        self.notice = ""
        self.tray = None
        self.tray_events = queue.Queue()
        self.closed = False
        self.busy = False
        self.tab = 0
        self.report_req = 0.0
        self.report_stamp = None
        self.days = []
        self.upd = {"state":"idle", "build":0, "url":None, "sha":None, "pct":0, "msg":""}
        self.auto_deadline = time.monotonic() + 30 if self.cfg.get("autostart") and live else None
        page.title = "Silent PC"
        page.theme = ft.Theme(use_material3=True, color_scheme_seed=SEED)
        page.theme_mode = ft.ThemeMode.DARK
        page.bgcolor = BG
        page.padding = 0
        page.window.width = 530
        page.window.height = 700
        page.window.min_width = 440
        page.window.min_height = 520
        page.window.prevent_close = True
        page.window.on_event = self.window_event
        self.build()
        if live:
            self.apply_network()
            self.ctrl.start()
            self.refresh_devices()
            self.start_tray()
            if "--tray" in sys.argv and self.tray is not None:
                page.window.visible = False
            page.run_task(self.poll)
            page.run_task(self.initial_update)

    def build(self):
        self.connection = label("Ricerca tablet...", 12, MUTED)
        self.connection_detail = label("Nessuna connessione", 12, MUTED)
        self.mode = ft.SegmentedButton(
            segments=[segment("editing", "Editing", I.MOVIE_OUTLINED),
                      segment("free", "Lavoro libero", I.PALETTE_OUTLINED)],
            selected={"editing"}, disabled=True, on_change=self.change_mode)
        self.mode_caption = label("In attesa del tablet", 12, MUTED)
        self.state = label("Ascolto disattivato", 18, INK, ft.FontWeight.W_600)
        self.state_detail = label("", 12, MUTED)
        self.state_icon = ft.Icon(I.HEADPHONES_OUTLINED, size=25, color=MUTED)
        self.play = ft.FilledTonalButton("Riproduci", icon=I.PLAY_ARROW_ROUNDED,
                                  expand=True, disabled=True, on_click=lambda e:self.transport(False))
        self.pause = ft.FilledTonalButton("Pausa", icon=I.PAUSE_ROUNDED,
                                   expand=True, disabled=True, on_click=lambda e:self.transport(True))
        self.toggle_media = ft.OutlinedButton("Play / Pausa", icon=I.PLAY_CIRCLE_OUTLINE,
                                               visible=False, expand=True, disabled=True,
                                               on_click=lambda e:self.transport(True))
        self.listen = ft.OutlinedButton("Avvia ascolto", icon=I.HEARING, disabled=True,
                                        on_click=self.toggle_listen)
        self.send = ft.FilledButton("Avvia invio", icon=I.CAST, on_click=self.toggle_sender)
        self.audio_status = label("Trasmissione disattivata", 12, MUTED)
        self.level = ft.ProgressBar(value=0, height=6, color=SEED, bgcolor="#4A405F")
        self.level_label = label("Livello 0 / soglia 40", 11, MUTED)
        self.message = label("", 12, ORANGE)
        self.message.visible = False
        header = ft.Row([
            ft.Container(width=44, height=44, border_radius=16, bgcolor="#3B2E57",
                         alignment=ft.alignment.center, content=ft.Icon(I.PAUSE_ROUNDED, color=SEED, size=28)),
            ft.Column([label("Silent", 25, INK, ft.FontWeight.BOLD), self.connection], spacing=0, expand=True),
            ft.IconButton(icon=I.REFRESH_ROUNDED, tooltip="Aggiornamenti", on_click=lambda e:self.navigate(2)),
        ], alignment=ft.MainAxisAlignment.SPACE_BETWEEN)
        self.home = ft.Column([
            panel(label("Modalità di lavoro", 15, INK, ft.FontWeight.W_600),
                  self.mode, self.mode_caption),
            panel(ft.Row([ft.Container(content=self.state_icon, bgcolor="#362D4A", border_radius=16,
                                        width=48,height=48, alignment=ft.alignment.center),
                          ft.Column([self.state,self.state_detail], expand=True, spacing=3)]),
                  ft.Row([self.pause,self.play,self.toggle_media], spacing=8, alignment=ft.MainAxisAlignment.CENTER),
                  self.listen),
            panel(ft.Row([ft.Column([label("Audio PC", 15, INK, ft.FontWeight.W_600),
                                    self.audio_status], spacing=3, expand=True), self.send]),
                  self.level,self.level_label),
            self.message
        ], spacing=12)
        self.source = ft.Dropdown(label="Sorgente audio Windows", options=[],
                                  on_change=lambda e:self.save(), expand=True)
        self.thr = self.make_slider("threshold",0,100,1,int(self.cfg.get("threshold",40)))
        self.delay = self.make_slider("delay",1,60,1,int(self.cfg.get("delay",5)))
        self.minms = self.make_slider("minMs",0,1000,50,int(self.cfg.get("minMs",300)))
        self.only = ft.Switch(label="Pausa solo se in riproduzione",value=bool(self.cfg.get("onlyPlaying",True)),
                              on_change=lambda e:self.change_setting("onlyPlaying",e.control.value))
        self.single = ft.Switch(label="Usa un unico tasto play/pausa",value=bool(self.cfg.get("toggle",False)),
                                on_change=lambda e:self.change_setting("toggle",e.control.value))
        self.auto = ft.Switch(label="Trova tablet automaticamente",value=bool(self.cfg.get("auto",True)),
                              on_change=self.network_change)
        self.ip = ft.TextField(label="Indirizzo IP o nome",value=str(self.cfg.get("ip","")),
                               disabled=self.auto.value,on_submit=self.network_change)
        self.pin = ft.TextField(label="PIN di abbinamento",value=str(self.cfg.get("pin","")),password=True,
                                can_reveal_password=True,on_submit=self.network_change)
        self.auto_send = ft.Switch(label="Avvia invio all'apertura",value=bool(self.cfg.get("autostart",False)),
                                   on_change=lambda e:self.save())
        self.startup = ft.Switch(label="Avvia con Windows",value=core.startup_enabled() if self.live else False,
                                 on_change=self.startup_change)
        self.to_tray = ft.Switch(label="Chiudi nella tray",value=bool(self.cfg.get("toTray",True)),
                                 on_change=lambda e:self.save())
        self.upd_label = label("Controllo non ancora eseguito",12,MUTED)
        self.upd_progress = ft.ProgressBar(value=0,visible=False,color=SEED)
        self.upd_btn = ft.FilledTonalButton("Controlla aggiornamenti",icon=I.SYSTEM_UPDATE_ALT,
                                           on_click=self.update_action)
        self.settings = ft.Column([
            panel(label("Audio e automazione",18,INK,ft.FontWeight.W_600),
                  ft.Row([self.source,ft.IconButton(icon=I.REFRESH,tooltip="Aggiorna sorgenti",
                                                    on_click=lambda e:self.refresh_devices())]),
                  self.thr,self.delay,self.minms,self.only,self.single),
            panel(label("Connessione",16,INK,ft.FontWeight.W_600),self.connection_detail,
                  self.auto,self.ip,self.pin,
                  ft.OutlinedButton("Applica connessione",icon=I.WIFI,on_click=self.network_change)),
            panel(label("Windows",16,INK,ft.FontWeight.W_600),self.auto_send,self.startup,self.to_tray,
                  ft.TextButton("Esci da Silent",icon=I.EXIT_TO_APP,on_click=self.exit_click)),
            panel(label("Aggiornamenti",16,INK,ft.FontWeight.W_600),
                  self.upd_label,self.upd_progress,self.upd_btn,
                  label("Silent PC "+VERSION+" / build "+str(core.BUILD),11,MUTED))
        ],spacing=12)
        self.report_summary = label("In attesa dei dati",14,MUTED)
        self.report_rows = ft.Column([],spacing=10)
        self.report = ft.Column([
            panel(ft.Row([label("Registro lavoro",18,INK,ft.FontWeight.W_600),
                          ft.IconButton(icon=I.CONTENT_COPY,tooltip="Copia report",on_click=self.copy_report)],
                         alignment=ft.MainAxisAlignment.SPACE_BETWEEN),
                  self.report_summary,self.report_rows),
            label("Le stime conservano la logica di rilevamento della versione precedente.",12,MUTED)
        ],spacing=12)
        self.content = ft.Column([self.home],expand=True,scroll=ft.ScrollMode.AUTO,
                                 horizontal_alignment=ft.CrossAxisAlignment.STRETCH)
        self.navigation = ft.NavigationBar(selected_index=0, bgcolor=SURFACE, indicator_color="#45365F",
            destinations=[
                ft.NavigationBarDestination(icon=I.HOME_OUTLINED,selected_icon=I.HOME,label="Telecomando"),
                ft.NavigationBarDestination(icon=I.INSIGHTS_OUTLINED,selected_icon=I.INSIGHTS,label="Report"),
                ft.NavigationBarDestination(icon=I.SETTINGS_OUTLINED,selected_icon=I.SETTINGS,label="Impostazioni")],
            on_change=lambda e:self.navigate(e.control.selected_index))
        self.page.add(ft.Column([
            ft.Container(content=header,padding=ft.padding.only(left=20,right=14,top=14,bottom=8)),
            ft.Container(content=self.content,padding=ft.padding.symmetric(horizontal=16),expand=True),
            ft.Container(content=self.navigation, border_radius=26, clip_behavior=ft.ClipBehavior.ANTI_ALIAS, border=ft.border.all(1,"#40364F"), margin=ft.margin.only(left=12,right=12,bottom=10))],spacing=6,expand=True))
        self.update_ui()

    def make_slider(self,key,lo,hi,step,value):
        title={"threshold":"Soglia audio","delay":"Ritardo ripartenza","minMs":"Durata minima suono"}[key]
        text=label("",12,INK)
        slider=ft.Slider(min=lo,max=hi,divisions=(hi-lo)//step,value=value,
                         on_change=lambda e:self.slider_preview(key,e.control.value),
                         on_change_end=lambda e:self.change_setting(key,int(e.control.value)))
        slider.data=key
        box=ft.Column([text,slider],spacing=0)
        box.data={"slider":slider,"text":text,"title":title}
        return box

    def slider_preview(self,key,value):
        self.pending[key]=(int(value),time.monotonic()+3,False)
        self.update_slider_labels()
        self.page.update()

    def update_slider_labels(self):
        for key,box in (("threshold",self.thr),("delay",self.delay),("minMs",self.minms)):
            val=int(box.data["slider"].value)
            unit={"threshold":"","delay":" s","minMs":" ms"}[key]
            box.data["text"].value=box.data["title"]+": "+str(val)+unit

    def navigate(self,index):
        self.tab=index
        self.navigation.selected_index=index
        self.content.controls=[(self.home,self.report,self.settings)[index]]
        if index==1:
            self.report_req=0
        self.update_ui()

    def apply_network(self):
        self.ctrl.pin=self.pin.value.strip()
        self.ctrl.manual=None if self.auto.value else core.resolve_host(self.ip.value.strip())
        self.ip.disabled=self.auto.value

    def network_change(self,e):
        self.apply_network()
        self.save()
        self.update_ui()

    def startup_change(self,e):
        if not core.set_startup(e.control.value):
            e.control.value=core.startup_enabled()
            self.notice="Impossibile modificare l'avvio di Windows"
        self.update_ui()

    def save(self):
        self.cfg.update({"auto":bool(self.auto.value),"ip":self.ip.value.strip(),"pin":self.pin.value.strip(),
                         "autostart":bool(self.auto_send.value),"toTray":bool(self.to_tray.value),
                         "threshold":int(self.thr.data["slider"].value),"delay":int(self.delay.data["slider"].value),
                         "minMs":int(self.minms.data["slider"].value),"onlyPlaying":bool(self.only.value),
                         "toggle":bool(self.single.value)})
        idx=self.source.value
        if idx is not None and str(idx).isdigit() and int(idx)<len(self.devices):
            self.cfg["device"]=self.devices[int(idx)][0]
        if self.live:
            core.save_config(self.cfg)

    def refresh_devices(self):
        if core.pyaudio is None or self.sender.running:
            return
        try:
            p=core.pyaudio.PyAudio()
            try:
                self.devices,default=core.list_devices(p)
            finally:
                p.terminate()
            names=[d[0] for d in self.devices]
            keep=self.cfg.get("device")
            self.source.options=[ft.dropdown.Option(str(i),name) for i,name in enumerate(names)]
            self.source.value=str(names.index(keep) if keep in names else default) if names else None
        except Exception as exc:
            self.notice="Audio Windows: "+str(exc)
        self.update_ui()

    def change_setting(self,key,value):
        if self.ctrl.status() is None:
            self.pending.pop(key,None)
            return
        self.pending[key]=(value,time.monotonic()+3,True)
        self.ctrl.send({"cmd":"set",key:value})
        self.save()
        self.update_ui()

    def change_mode(self,e):
        st=self.ctrl.status()
        if not st or not st.get("set",{}).get("modeControl"):
            return
        target="free" in e.control.selected
        self.mode_pending=(target,time.monotonic()+5,time.monotonic())
        self.mode_error=""
        self.ctrl.send({"cmd":"set","suspended":target})
        self.update_ui()

    def transport(self,pause):
        if self.ctrl.status() is not None:
            self.ctrl.send({"cmd":"test_pause" if pause else "test_play"})

    def toggle_listen(self,e):
        st=self.ctrl.status()
        if st is not None:
            self.ctrl.send({"cmd":"stop"} if st.get("running") else {"cmd":"start"})

    async def toggle_sender(self,e=None):
        if self.busy:
            return
        self.busy=True
        self.notice=""
        self.update_ui()
        try:
            if self.sender.running:
                await asyncio.to_thread(self.sender.stop)
                self.ctrl.send({"cmd":"stop"})
            else:
                st=self.ctrl.status()
                ip=self.ctrl.target_ip()
                if not ip or st is None:
                    raise RuntimeError("Collega il tablet prima di avviare l'invio")
                if self.source.value is None or not self.devices:
                    raise RuntimeError("Nessuna sorgente audio Windows disponibile")
                await asyncio.to_thread(self.sender.start,self.devices[int(self.source.value)][1],ip)
                self.ctrl.send({"cmd":"start","source":"pc"})
                self.save()
        except Exception as exc:
            if self.sender.running:
                await asyncio.to_thread(self.sender.stop)
            self.notice=str(exc)
        finally:
            self.busy=False
            self.update_ui()

    def sync_settings(self,st):
        settings=st.get("set",{}) if st else {}
        controls={"threshold":self.thr.data["slider"],"delay":self.delay.data["slider"],
                  "minMs":self.minms.data["slider"],"onlyPlaying":self.only,"toggle":self.single}
        now=time.monotonic()
        for key,control in controls.items():
            control.disabled=not bool(st)
            if key not in settings:
                continue
            actual=settings[key]
            if key in self.pending:
                wanted,deadline,sent=self.pending[key]
                if (sent and actual==wanted) or now>=deadline:
                    del self.pending[key]
                else:
                    continue
            control.value=actual
        self.update_slider_labels()
        supported=bool(settings.get("modeControl"))
        confirmed=bool(settings.get("suspended",False))
        if self.mode_pending:
            target,deadline,sent=self.mode_pending
            if supported and confirmed==target:
                self.mode_pending=None
            elif now>=deadline or not supported:
                self.mode_pending=None
                self.mode_error="Cambio non confermato. Riprova."
            elif now-sent>=0.5:
                self.ctrl.send({"cmd":"set","suspended":target})
                self.mode_pending=(target,deadline,now)
        self.mode.selected={"free" if confirmed else "editing"}
        self.mode.disabled=not supported or self.mode_pending is not None
        if not st:
            desc="Collega il tablet per scegliere la modalita."
        elif not supported:
            desc="Aggiorna Silent sul tablet."
        elif self.mode_pending:
            desc="In attesa di conferma dal tablet..."
        elif self.mode_error:
            desc=self.mode_error
        elif confirmed:
            desc="Color, documenti, web: riproduzione senza interruzioni."
        else:
            desc="Montaggio e audio: pausa automatica quando il PC suona."
        self.mode_caption.value=desc

    def update_ui(self):
        if self.closed:
            return
        st=self.ctrl.status()
        self.sync_settings(st)
        connected=st is not None
        sending=self.sender.running
        listening=bool(st and st.get("running"))
        self.connection.value="Tablet collegato" if connected else ("PIN richiesto" if self.ctrl.is_locked() else "Tablet non collegato")
        self.connection.color=GREEN if connected else MUTED
        self.connection_detail.value=(str(st.get("name","Tablet"))+" / "+str(self.ctrl.target_ip())+
                                       " / build "+str(st.get("build","?"))) if connected else self.connection.value
        self.state.value="Ascolto attivo" if listening else "Ascolto disattivato"
        self.state_icon.color=GREEN if listening else MUTED
        self.state_icon.name=I.HEARING if listening else I.HEARING_DISABLED
        self.state_detail.value=str(st.get("text","")) if listening else ("Comandi manuali disponibili" if connected else "Connetti il tablet")
        single=bool(st and st.get("set",{}).get("toggle"))
        self.play.visible=self.pause.visible=not single
        self.toggle_media.visible=single
        self.play.disabled=self.pause.disabled=self.toggle_media.disabled=not connected
        self.listen.disabled=not connected
        self.listen.text="Ferma ascolto" if listening else "Avvia ascolto"
        self.listen.icon=I.STOP_CIRCLE_OUTLINED if listening else I.HEARING
        self.send.disabled=self.busy or (not sending and (not connected or core.pyaudio is None))
        self.send.text="Ferma invio" if sending else "Avvia invio"
        self.send.icon=I.STOP if sending else I.CAST
        self.audio_status.value="Trasmissione attiva" if sending else "Trasmissione disattivata"
        level=int(self.sender.level if sending else (st.get("level",0) if listening else 0))
        thr=int(st.get("threshold",40) if connected else self.thr.data["slider"].value)
        self.level.value=max(0,min(1,level/100))
        self.level_label.value="Livello %d / soglia %d"%(level,thr)
        self.source.disabled=sending or self.busy
        self.message.value=self.notice or self.sender.error or self.sender.audio_msg
        self.message.visible=bool(self.message.value)
        self.render_update()
        self.page.update()

    def render_report(self):
        item=self.ctrl.report()
        if not item:
            self.report_summary.value="In attesa dei dati dal tablet" if self.ctrl.status() else "Tablet non collegato"
            return
        data,stamp=item
        if stamp==self.report_stamp:
            return
        self.report_stamp=stamp
        self.days=[(str(x[0]),int(x[1]),int(x[2])) for x in data.get("days",[]) if len(x)>=3]
        if not self.days:
            self.report_summary.value="Nessun dato registrato"
            self.report_rows.controls=[]
            return
        _,w,p=self.days[0]
        self.report_summary.value="Oggi  "+core.fmt_dur(w)+" lavoro / "+core.fmt_dur(p)+" riproduzione"
        self.report_rows.controls=[
            ft.Column([ft.Row([label(core.day_label(iso,i),12,INK),
                              label(core.fmt_dur(w)+" / "+core.fmt_dur(p),11,MUTED)],
                             alignment=ft.MainAxisAlignment.SPACE_BETWEEN),
                       ft.ProgressBar(value=core.pct_work(w,p)/100,color=SEED,bgcolor="#4A405F",height=6)],
                      spacing=4)
            for i,(iso,w,p) in enumerate(self.days)]

    def copy_report(self,e):
        self.page.set_clipboard(core.report_text(self.days))

    async def initial_update(self):
        await asyncio.sleep(2)
        if not self.closed:
            await self.check_update()

    async def check_update(self):
        if self.upd["state"] in ("checking","downloading","restarting"):
            return
        self.upd.update(state="checking",msg="")
        self.update_ui()
        try:
            build,url,sha=await asyncio.to_thread(core.check_update)
            self.upd.update(build=build,url=url,sha=sha,state="available" if build>core.BUILD and url else "uptodate")
        except Exception as exc:
            self.upd.update(state="error",msg=str(exc))
        self.update_ui()

    async def update_action(self,e):
        if self.upd["state"]!="available":
            await self.check_update()
            return
        if not core.is_frozen():
            self.upd.update(state="error",msg="Usa l'EXE per aggiornarti")
            self.update_ui()
            return
        self.upd.update(state="downloading",pct=0)
        self.update_ui()
        stage=None
        try:
            if not os.path.isfile(sys.executable):
                raise RuntimeError("EXE originale spostato")
            stage=tempfile.mkdtemp(prefix="Silent-update-")
            dest=os.path.join(stage,"Silent-PC.update.exe")
            await asyncio.to_thread(core.download_file,self.upd["url"],dest,
                                     lambda pct:self.upd.update(pct=pct))
            if os.path.getsize(dest)<1_000_000:
                raise RuntimeError("Download incompleto")
            if self.upd["sha"] and await asyncio.to_thread(core.file_sha256,dest)!=self.upd["sha"]:
                raise RuntimeError("SHA-256 non valido")
            await asyncio.to_thread(core.apply_update,dest)
            self.upd.update(state="restarting")
            self.update_ui()
            await self.shutdown()
        except Exception as exc:
            if stage:
                shutil.rmtree(stage,ignore_errors=True)
            self.upd.update(state="error",msg=str(exc))
            self.update_ui()

    def render_update(self):
        state=self.upd["state"]
        self.upd_btn.disabled=state in ("checking","downloading","restarting")
        self.upd_btn.text="Aggiorna ora" if state=="available" else "Controlla aggiornamenti"
        self.upd_progress.visible=state=="downloading"
        self.upd_progress.value=self.upd["pct"]/100
        messages={"idle":"Controllo non ancora eseguito","checking":"Controllo in corso...",
                  "available":"Disponibile build "+str(self.upd["build"]),"uptodate":"Sei aggiornato",
                  "downloading":"Download "+str(self.upd["pct"])+"%","restarting":"Riavvio...",
                  "error":self.upd["msg"]}
        self.upd_label.value=messages.get(state,"")

    def start_tray(self):
        try:
            tray=core.TrayIcon("Silent PC",core.resource_path("silent.ico"),self.tray_events.put,
                               lambda:"Ferma invio" if self.sender.running else "Avvia invio")
            if tray.start():
                self.tray=tray
        except Exception:
            self.tray=None

    async def poll(self):
        while not self.closed:
            try:
                while True:
                    event=self.tray_events.get_nowait()
                    if event=="show":
                        self.page.window.visible=True
                        self.page.update()
                    elif event=="toggle":
                        await self.toggle_sender()
                    elif event=="quit":
                        await self.shutdown()
                        return
            except queue.Empty:
                pass
            if self.sender.running:
                self.sender.set_target(self.ctrl.target_ip())
            if self.auto_deadline:
                if self.ctrl.status() is not None:
                    self.auto_deadline=None
                    await self.toggle_sender()
                elif time.monotonic()>self.auto_deadline:
                    self.auto_deadline=None
                    self.notice="Tablet non trovato per l'avvio automatico"
            if self.tab==1:
                if time.monotonic()-self.report_req>5:
                    self.report_req=time.monotonic()
                    self.ctrl.send({"cmd":"get_report"})
                self.render_report()
            self.update_ui()
            await asyncio.sleep(.3)

    async def window_event(self,e):
        if str(e.data).lower()=="close":
            self.save()
            if self.tray is not None and self.to_tray.value:
                self.page.window.visible=False
                self.page.update()
            else:
                await self.shutdown()

    async def exit_click(self,e):
        await self.shutdown()

    async def shutdown(self):
        if self.closed:
            return
        self.closed=True
        self.save()
        if self.tray is not None:
            await asyncio.to_thread(self.tray.stop)
        if self.sender.running:
            await asyncio.to_thread(self.sender.stop)
            self.ctrl.send({"cmd":"stop"})
        self.ctrl.close()
        self.page.window.destroy()

def self_test():
    from types import SimpleNamespace
    import flet_desktop
    assert core.pyaudio is not None, "WASAPI dependency missing"
    if sys.platform=="win32":
        assert Path(flet_desktop.get_package_bin_dir(),"flet","flet.exe").is_file(), "Flutter desktop runtime missing"
    page=SimpleNamespace(window=SimpleNamespace(),add=lambda *x:None,update=lambda:None)
    app=Desktop(page,live=False)
    assert app.mode.disabled
    sent=[]
    status={"name":"Test","running":True,"build":134,"set":{"modeControl":True,"suspended":False,"toggle":False,
            "threshold":5,"delay":20,"minMs":300,"onlyPlaying":True}}
    app.ctrl.status=lambda:status
    app.ctrl.send=lambda data:sent.append(data)
    app.update_ui()
    assert not app.mode.disabled and app.mode.selected=={"editing"}
    app.mode.selected={"free"}
    app.change_mode(SimpleNamespace(control=app.mode))
    assert sent[-1]=={"cmd":"set","suspended":True} and app.mode.disabled
    status["set"]["suspended"]=True
    app.update_ui()
    assert app.mode.selected=={"free"} and not app.mode.disabled
    app.mode.selected={"editing"}
    app.change_mode(SimpleNamespace(control=app.mode))
    assert sent[-1]=={"cmd":"set","suspended":False} and app.mode.disabled
    status["set"]["suspended"]=False
    app.update_ui()
    assert app.mode.selected=={"editing"} and not app.mode.disabled
    assert app.play.text=="Riproduci" and app.pause.text=="Pausa"
    app.navigate(1);app.navigate(2);app.navigate(0)
    app.transport(True)
    assert sent[-1]=={"cmd":"test_pause"}
    app.transport(False)
    assert sent[-1]=={"cmd":"test_play"}
    app.ctrl.status=lambda:None
    app.update_ui()
    assert app.play.disabled and app.pause.disabled and app.mode.disabled
    if len(sys.argv)>2:
        Path(sys.argv[2]).write_text("OK",encoding="utf-8")

def main(page):
    Desktop(page)

if __name__=="__main__":
    if "--self-test" in sys.argv:
        self_test()
        sys.exit(0)
    mutex=None
    if sys.platform=="win32":
        k32=ctypes.WinDLL("kernel32",use_last_error=True)
        k32.CreateMutexW.restype=ctypes.c_void_p
        mutex=k32.CreateMutexW(None,False,"Local\\SilentPCSender")
        if ctypes.get_last_error()==183:
            ctypes.windll.user32.MessageBoxW(None,"Silent e gia in esecuzione. Controlla la tray.","Silent PC",0x40)
            sys.exit(0)
    try:
        ft.app(target=main,view=ft.AppView.FLET_APP_HIDDEN if "--tray" in sys.argv else ft.AppView.FLET_APP)
    except Exception:
        try:
            Path.home().joinpath("Silent-startup-error.log").write_text(traceback.format_exc(),encoding="utf-8")
        except OSError:
            pass
        raise
