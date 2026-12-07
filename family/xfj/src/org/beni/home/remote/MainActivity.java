package org.beni.home.remote;

import android.Manifest;
import android.app.Activity;
import android.app.AlertDialog;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.media.AudioFormat;
import android.media.AudioRecord;
import android.media.MediaRecorder;
import android.os.Bundle;
import android.os.Handler;
import android.os.SystemClock;
import android.view.Gravity;
import android.view.KeyEvent;
import android.view.MotionEvent;
import android.view.View;
import android.widget.*;
import org.json.JSONObject;
import java.io.*;
import java.net.*;
import java.security.MessageDigest;
import java.security.cert.X509Certificate;
import java.util.concurrent.*;
import java.util.concurrent.atomic.AtomicInteger;
import javax.net.ssl.*;

/** Household remote app for XFJ handhelds; preserves the device's default HOME launcher. */
public class MainActivity extends Activity {
    // Generated build config contains only the LAN URL and public certificate pin.
    volatile String baseUrl=BuildConfig.SERVER_URL;
    private volatile String token="", lease="", clientId="";
    volatile boolean visible=false, armed=false, canMove=false, preview=false, talking=false;
    volatile boolean serverReachable=false;
    volatile boolean connected=false,demo=false,requestingArm=false,haltPending=false;
    boolean demoPreview=true;
    private float demoX, demoY, demoHeading;
    volatile boolean testingKeys=false;
    volatile boolean photoActive=false, photoPending=false;
    private volatile boolean voiceWorkerActive=false;
    boolean demoPhotoActive=false;
    boolean questionMode=false;
    volatile JSONObject hunt;
    private volatile String huntPhotoId="";
    private volatile Bitmap huntPhoto;
    Bitmap huntPhoto(){return huntPhoto;}
    private void updateHunt(JSONObject state) {
        hunt=state;
        String id=state==null?"":state.optString("evidence","");
        if(!id.matches("[0-9a-f]{24}"))id="";
        if(!id.equals(huntPhotoId)){
            huntPhoto=null;
            huntPhotoId=id;
        }
    }
    private void refreshHuntPhoto(){
        String id=huntPhotoId;
        if(!visible||id.isEmpty()||huntPhoto!=null||!panel.page.equals("hunt"))return;
        try {
            byte[] bytes=request("/api/remote/hunt/evidence/"+id,null,"application/json",2000);
            Bitmap photo=BitmapFactory.decodeByteArray(bytes,0,bytes.length);
            ui.post(()->{
                if(id.equals(huntPhotoId)&&photo!=null){huntPhoto=photo;panel.refresh();}
            });
        }catch(Exception ignored){ /* Task status and remote control use a separate poll. */ }
    }
    void acceptHunt(){
        JSONObject current=hunt;
        if(current==null||current.isNull("offer")||demo)return;
        String offer=current.optString("offer");
        commands.execute(()->{
            try{json("/api/remote/hunt/confirm",new JSONObject().put("offer",offer),5000);}
            catch(Exception e){message("带路邀请已失效或连接中断，请核对任务进度");}
        });
    }
    private volatile int voiceGeneration=0;
    final HardwareKeyTrial keyTrial=new HardwareKeyTrial();
    final HardwareKeyCommands physicalKeys = new HardwareKeyCommands(new HardwareKeyCommands.Actions(){
        public void shutter(){togglePhoto();}
        public boolean startVoice(){
            if(!demo)return startTalk(true);
            talk.setText("离线喊话试用");
            message("离线试用 · 松开语音键结束");
            return true;
        }
        public void stopVoice(){stopTalk();talk.setText(talkButtonLabel());}
        public void cancelVoice(){cancelTalk();talk.setText(talkButtonLabel());}
    });
    private float forward, turn, pitch, yaw;
    volatile boolean frameAvailable=false;
    private volatile long frameDeadlineMs;
    SmallScreenPanel panel;
    private volatile long offsetMs=0;
    private long sequence=0;
    final Object inputLock=new Object();
    private final Handler ui=new Handler();
    private final Runnable voiceHold=()->physicalKeys.voiceHeld(SystemClock.uptimeMillis());
    private final ExecutorService commands=Executors.newSingleThreadExecutor();
    private final ExecutorService stopCommands=Executors.newSingleThreadExecutor();
    private final AtomicInteger controlGeneration=new AtomicInteger();
    private final ScheduledExecutorService polls=Executors.newScheduledThreadPool(2);
    TextView status, hint, voiceHint;
    ImageView image;
    Button arm, previewButton, photoButton, stand, fold, talk;
    EditText code, url;
    private SharedPreferences prefs;
    private volatile AudioRecord recorder;

    @Override public void onCreate(Bundle state){
        super.onCreate(state);
        prefs=getSharedPreferences("beni-remote",MODE_PRIVATE);
        token=prefs.getString("token","");clientId=prefs.getString("client_id","");
        String savedUrl=prefs.getString("url",BuildConfig.SERVER_URL);
        // A signed build can update its pinned LAN endpoint while preserving the pairing and explicit USB mode.
        baseUrl=savedUrl.startsWith("https://")&&BuildConfig.SERVER_URL.startsWith("https://")
                ? BuildConfig.SERVER_URL : savedUrl;
        if(!baseUrl.equals(savedUrl))prefs.edit().putString("url",baseUrl).apply();
        panel=new SmallScreenPanel(this);
        polls.scheduleWithFixedDelay(this::refreshState,0,1,TimeUnit.SECONDS);
        polls.scheduleWithFixedDelay(this::refreshFrame,0,150,TimeUnit.MILLISECONDS);
        ui.post(new Runnable(){public void run(){
            if(isFinishing()||isDestroyed())return;
            if(visible&&demo&&panel.displaysPreview())updateDemoPreview();
            ui.postDelayed(this,100);
        }});
        Thread heartbeat=new Thread(()->{
            while(!isFinishing()&&!isDestroyed()){
                long start=System.nanoTime();
                if(visible&&armed&&!demo){
                    int generation=controlGeneration.get();
                    String grant=lease;
                    try{
                        JSONObject axes=new JSONObject();
                        synchronized(inputLock){
                            boolean allowed=canDrive();
                            if(!allowed&&(forward!=0||turn!=0||pitch!=0||yaw!=0))clearHeld();
                            axes.put("forward",allowed?forward:0);
                            axes.put("turn",allowed?turn:0);
                            axes.put("yaw",allowed?yaw:0);
                            axes.put("pitch",allowed?pitch:0);
                        }
                        JSONObject body=new JSONObject().put("action","input").put("lease",grant).put("sequence",sequence++).put("axes",axes).put("sent_at",System.currentTimeMillis()+offsetMs);
                        if(generation==controlGeneration.get()&&visible&&armed&&!demo&&lease.equals(grant)){
                            JSONObject reply=json("/api/remote/command",body,240);
                            if(generation==controlGeneration.get()){
                                if(!reply.optBoolean("armed"))loseControl("遥控已停用，请重新启用");
                                else if(!reply.optBoolean("can_move")&&canMove){canMove=false;clearHeld();}
                            }
                        }
                    }catch(Exception error){if(generation==controlGeneration.get())loseControl("控制通信中断，遥控已停用");}
                }
                try{Thread.sleep(Math.max(1,50-(System.nanoTime()-start)/1000000));}catch(InterruptedException e){return;}
            }
        },"beni-control-heartbeat");heartbeat.setDaemon(true);heartbeat.start();
    }
    void updateStick(boolean camera,float vertical,float horizontal){
        synchronized(inputLock){
            if(!demo&&!canDrive())vertical=horizontal=0;
            if(camera){pitch=vertical;yaw=horizontal;}
            else{forward=vertical;turn=horizontal;}
        }
    }
    void clearHeld(){
        synchronized(inputLock){forward=turn=pitch=yaw=0;}
        if(panel!=null&&panel.stick!=null){
            ThumbStick current=panel.stick;
            ui.post(current::reset);
        }
    }
    boolean canDrive(){return visible&&armed&&connected&&preview&&frameAvailable&&
        SystemClock.elapsedRealtime()<frameDeadlineMs&&canMove&&!haltPending;}
    private void loseControl(String reason){
        controlGeneration.incrementAndGet();armed=false;canMove=false;lease="";clearHeld();
        message(reason);ui.post(()->panel.refresh());
    }
    private void updateDemoPreview(){
        if(!demoPreview)return;
        boolean moving;
        synchronized(inputLock){
            demoX=Math.max(-1,Math.min(1,demoX+turn*.065f));
            demoY=Math.max(-1,Math.min(1,demoY+forward*.065f));
            demoHeading=Math.max(-1,Math.min(1,demoHeading+yaw*.065f));
            moving=forward!=0||turn!=0||pitch!=0||yaw!=0;
        }
        panel.showDemoFrame(demoX,demoY,demoHeading,moving);
    }
    private volatile String hintText="";
    private volatile long hintUntilMs=0;
    String activeHint(){return SystemClock.elapsedRealtime()<hintUntilMs?hintText:"";}
    void message(String text){
        final String clean=text==null?"":text;
        hintText=clean;
        hintUntilMs=clean.isEmpty()?0:SystemClock.elapsedRealtime()+4000;
        ui.post(()->{
            if(hint!=null)hint.setText(clean);
            if(panel!=null)panel.refresh();
            if(!clean.isEmpty()){
                Toast.makeText(this,clean,Toast.LENGTH_SHORT).show();
                ui.postDelayed(()->{if(!isFinishing()&&!isDestroyed()&&panel!=null)panel.refresh();},4050);
            }
        });
    }
    void pair(){
        final String candidate=url.getText().toString().trim(), pin=code.getText().toString().trim();
        if(!candidate.equals("http://127.0.0.1:18770")&&!candidate.equals(BuildConfig.SERVER_URL)){message("仅允许本机 USB 地址或预先配置信任证书的家庭地址");return;}
        commands.execute(()->{try{
            if(armed||talking)throw new IOException("先停用遥控并结束喊话");
            baseUrl=candidate;JSONObject value=json("/api/remote/pair",new JSONObject().put("code",pin),3000);
            token=value.getString("token");clientId=value.getString("client_id");
            prefs.edit().putString("token",token).putString("client_id",clientId).putString("url",baseUrl).apply();
            ui.post(()->code.setText(""));message(getString(R.string.remote_paired));
        }catch(Exception error){message(error.getMessage());}});
    }
    void togglePreview(){
        if(demo){demoPreview=!demoPreview;clearHeld();panel.refresh();return;}
        if(!connected){message("Beni 尚未连接，当前没有实时画面");return;}
        final boolean next=!preview;
        if(!next){frameAvailable=false;clearHeld();}
        int generation=controlGeneration.get();
        commands.execute(()->{if(generation!=controlGeneration.get())return;try{json("/api/remote/command",new JSONObject().put("action","preview").put("enabled",next),8000);message("已请求"+(next?"开启":"关闭")+"预览，等待设备确认");}catch(Exception e){message(e.getMessage());}});
    }
    void togglePhoto(){
        if(demo){
            demoPhotoActive=!demoPhotoActive;
            panel.refresh();
            message(demoPhotoActive?"离线试用 · 开始自动拍摄":"离线试用 · 结束自动拍摄");
            return;
        }
        if(photoPending)return;
        if(!connected){message("请先在 Mac 连接 Beni");return;}
        final boolean enabled=!photoActive;
        if(enabled&&armed){message("请先停用遥控，等 Beni 停稳");return;}
        if(enabled&&!preview){message("请先开启 Beni 镜头画面");return;}
        photoPending=true;
        panel.refresh();
        int generation=controlGeneration.get();
        commands.execute(()->{
            try{
                if(generation!=controlGeneration.get())return;
                JSONObject result=json("/api/remote/command",new JSONObject().put("action","autophoto").put("enabled",enabled).put("stop_any",!enabled),8000);
                photoActive=result.getBoolean("active");
                message(photoActive?"固定机位自动拍摄已开启":"自动拍摄已结束");
            }catch(Exception error){message(error.getMessage());}
            finally{photoPending=false;ui.post(()->panel.refresh());}
        });
    }
    void toggleArm(){
        if(demo){demo=false;release();panel.refresh();return;}
        if(!connected){demo=true;demoPreview=true;clearHeld();panel.refresh();message("离线演示，可试摇杆手感；不发送指令");return;}
        if(armed){release();return;}
        if(requestingArm||haltPending)return;
        int generation=controlGeneration.get();
        requestingArm=true;arm.setEnabled(false);
        commands.execute(()->{try{
            if(generation!=controlGeneration.get()||!visible||haltPending)return;
            JSONObject value=json("/api/remote/command",new JSONObject().put("action","arm"),8000);
            String grant=value.getString("lease");
            ui.post(()->{
                if(generation!=controlGeneration.get()||!visible||haltPending){sendStop("disarm",grant);return;}
                try{
                    lease=grant;sequence=value.optLong("next_sequence",0);offsetMs=value.getLong("server_time_ms")-System.currentTimeMillis();
                    canMove=value.optBoolean("can_move");armed=value.optBoolean("armed");
                    message("遥控已启用；起身后可拖动摇杆");panel.refresh();
                }catch(Exception error){sendStop("disarm",grant);loseControl(error.getMessage());}
            });
        }catch(Exception e){message(e.getMessage());}finally{requestingArm=false;ui.post(()->panel.refresh());}});
    }
    void release(){
        controlGeneration.incrementAndGet();
        final String grant=lease;armed=false;canMove=false;clearHeld();lease="";
        if(!grant.isEmpty())sendStop("disarm",grant);
    }
    void halt(){
        if(haltPending)return;
        controlGeneration.incrementAndGet();
        haltPending=true;armed=false;canMove=false;lease="";clearHeld();
        panel.refresh();message("正在请求暂停…");
        sendStop("halt","");
    }
    private void sendStop(String action,String grant){
        ExecutorService queue=action.equals("halt")?stopCommands:commands;
        if(queue.isShutdown())return;
        queue.execute(()->{
            try{
                JSONObject body=new JSONObject().put("action",action);
                if(!grant.isEmpty())body.put("lease",grant);
                JSONObject reply=json("/api/remote/command",body,2500);
                if(action.equals("halt"))message(reply.optBoolean("stop_confirmed")?"设备已确认暂停":"暂停请求已送达控制台，请确认机身停稳");
            }catch(Exception error){
                if(action.equals("halt"))message("未确认暂停："+error.getMessage());
            }finally{
                if(action.equals("halt")){haltPending=false;ui.post(()->panel.refresh());}
            }
        });
    }
    private JSONObject object(String key,String value){try{return new JSONObject().put(key,value);}catch(Exception e){return new JSONObject();}}
    void pose(String name){if(demo){message("离线演示："+(name.equals("stand")?"起身":"收纳")+"，未发送指令");return;}if(!armed){message("请先启用遥控");return;}clearHeld();try{sendCommand("pose",object("lease",lease).put("pose",name));}catch(Exception e){message("姿态请求无效");}}
    void confirmJump(){
        if(demo){message("离线演示：跳跃");return;}
        if(!canDrive()){message("请先开启预览、启用遥控并让 Beni 停稳");return;}
        clearHeld();
        new AlertDialog.Builder(this).setTitle("确认跳跃")
            .setMessage("请确认 Beni 周围和上方有空地，底盘已停稳。")
            .setNegativeButton("取消",null).setPositiveButton("跳跃",(dialog,which)->{
                if(!canDrive())return;
                try{sendCommand("jump",object("lease",lease).put("confirmed",true));}
                catch(Exception ignored){message("跳跃请求无效");}
            }).show();
    }
    void sendCommand(String action,JSONObject body){
        int generation=controlGeneration.get();
        commands.execute(()->{
            if(generation!=controlGeneration.get()||!visible||!armed||haltPending||!lease.equals(body.optString("lease")))return;
            if(action.equals("jump")&&!canDrive())return;
            try{body.put("action",action);json("/api/remote/command",body,8000);}
            catch(Exception error){message(error.getMessage());}
        });
    }
    private void refreshState(){
        if(!visible||testingKeys||demo||token.isEmpty())return;
        long start=System.currentTimeMillis();
        try{
            JSONObject value=json("/api/remote/state",null,2500);
            offsetMs=value.getLong("server_time_ms")-(start+System.currentTimeMillis())/2;
            JSONObject device=value.getJSONObject("device"),control=device.optJSONObject("control");
            serverReachable=true;
            connected=device.optBoolean("connected");preview=device.optBoolean("preview");
            if(!preview)frameAvailable=false;
            if(!photoPending)photoActive=value.optBoolean("autophoto_active",value.optBoolean("remote_photo_active"));
            canMove=control!=null&&control.optBoolean("can_move")&&preview&&value.optDouble("frame_age_s",999)<=.75;
            if(!canMove)clearHeld();
            if(armed&&(control==null||!control.optBoolean("armed")||!control.optString("owner").equals("remote:"+clientId))){controlGeneration.incrementAndGet();armed=false;lease="";clearHeld();}
            updateHunt(value.optJSONObject("hunt"));
            ui.post(()->panel.refresh());
        }catch(Exception error){hunt=null;huntPhoto=null;huntPhotoId="";serverReachable=false;connected=false;frameAvailable=false;canMove=false;clearHeld();ui.post(()->panel.refresh());}
    }
    private void refreshFrame(){
        if(visible&&panel.page.equals("hunt")){refreshHuntPhoto();return;}
        if(!visible||testingKeys||demo||token.isEmpty()||!preview||!panel.displaysPreview())return;
        long deadline=SystemClock.elapsedRealtime()+750;
        try{byte[] data=request("/api/remote/frame",null,"application/json",1200);Bitmap bitmap=data.length==0?null:BitmapFactory.decodeByteArray(data,0,data.length);
            ui.post(()->displayFrame(bitmap,deadline));
        }catch(Exception ignored){ui.post(()->displayFrame(null,0));}
    }
    private void displayFrame(Bitmap bitmap,long deadline){
        if(!visible||testingKeys||!preview||demo||!panel.displaysPreview())return;
        if(SystemClock.elapsedRealtime()>=deadline)bitmap=null;
        frameDeadlineMs=deadline;
        image.setImageBitmap(bitmap);
        if(frameAvailable!=(bitmap!=null)){
            frameAvailable=bitmap!=null;
            if(!frameAvailable)clearHeld();
            panel.refresh();
        }
    }
    String talkButtonLabel(){return questionMode?"按住提问":"按住说话";}

    boolean startTalk(){return startTalk(questionMode);}
    boolean startTalk(boolean question){
        if(voiceWorkerActive)return false;
        if(!connected||token.isEmpty()){message("请先在 Mac 连接 Beni");return false;}
        if(checkSelfPermission(Manifest.permission.RECORD_AUDIO)!=PackageManager.PERMISSION_GRANTED){
            requestPermissions(new String[]{Manifest.permission.RECORD_AUDIO},40);
            message("授权后，请重新按住语音键");
            return false;
        }
        final int generation=++voiceGeneration;
        voiceWorkerActive=true;
        talking=true;
        Thread worker=new Thread(()->{
            AudioRecord record=null;
            boolean streaming=false;
            try{
                if(!question){
                    json("/api/remote/voice/start",new JSONObject(),8000);
                    streaming=true;
                }
                if(!talking||!visible||voiceGeneration!=generation)return;
                int min=AudioRecord.getMinBufferSize(48000,AudioFormat.CHANNEL_IN_MONO,AudioFormat.ENCODING_PCM_16BIT);
                record=new AudioRecord(MediaRecorder.AudioSource.VOICE_RECOGNITION,48000,
                    AudioFormat.CHANNEL_IN_MONO,AudioFormat.ENCODING_PCM_16BIT,Math.max(min,19200));
                recorder=record;
                if(record.getState()!=AudioRecord.STATE_INITIALIZED)throw new IOException("无法打开小方机麦克风");
                record.startRecording();
                message(question?"正在录音，松开后识别":"正在向 Beni 喊话，松开结束");
                if(question) recordQuestion(record,generation);
                else streamVoice(record,generation);
            }catch(Exception error){
                if(visible&&voiceGeneration==generation)message(error.getMessage());
            }finally{
                talking=false;
                recorder=null;
                if(record!=null){try{record.stop();}catch(Exception ignored){}record.release();}
                if(streaming)try{json("/api/remote/voice/stop",new JSONObject(),1500);}catch(Exception ignored){}
                ui.post(()->talk.setText(talkButtonLabel()));
                voiceWorkerActive=false;
            }
        },"beni-push-to-talk");
        worker.start();
        talk.setText("松开结束");
        return true;
    }

    private void streamVoice(AudioRecord record,int generation)throws Exception{
        byte[] block=new byte[9600];
        int filled=0;
        while(talking&&visible&&voiceGeneration==generation){
            int count=record.read(block,filled,block.length-filled);
            if(count<0){if(talking)throw new IOException("麦克风读取失败");break;}
            filled+=count;
            if(filled==block.length){
                if(talking&&visible&&voiceGeneration==generation)request("/api/remote/voice/pcm",block,"application/octet-stream",800);
                filled=0;
            }
        }
    }

    private void recordQuestion(AudioRecord record,int generation)throws Exception{
        final int limit=48000*2*8;
        ByteArrayOutputStream pcm=new ByteArrayOutputStream();
        byte[] block=new byte[9600];
        while(talking&&visible&&voiceGeneration==generation&&pcm.size()<limit){
            int count=record.read(block,0,Math.min(block.length,limit-pcm.size()));
            if(count<0){if(talking)throw new IOException("麦克风读取失败");break;}
            pcm.write(block,0,count);
        }
        try{record.stop();}catch(Exception ignored){}
        talking=false;
        if(!visible||voiceGeneration!=generation)return;
        if(pcm.size()<24000)throw new IOException("请按住说一句完整的话");
        message("Mac 正在识别这句话");
        byte[] reply=request("/api/remote/voice/ask",pcm.toByteArray(),"application/octet-stream",58000);
        JSONObject result=new JSONObject(new String(reply,"UTF-8"));
        ui.post(()->{if(visible&&voiceGeneration==generation)showAnswer(result);});
    }

    private static String suggestionLabel(String suggestion){
        switch(suggestion){
            case "stand": return "起身";
            case "fold": return "收纳";
            case "forward": return "前进一步";
            case "backward": return "后退一步";
            case "turn_left": return "向左转";
            case "turn_right": return "向右转";
            case "jump": return "跳跃";
            case "preview_on": return "开启镜头画面";
            case "preview_off": return "关闭镜头画面";
            case "photo": return "拍照";
            case "look": return "看向我";
            case "halt": return "立即暂停";
            default: return "";
        }
    }

    private void runVoiceAction(String suggestion,String label){
        int generation=controlGeneration.get();
        commands.execute(()->{
            if(generation!=controlGeneration.get()||!visible||haltPending)return;
            try{
                JSONObject reply=json("/api/remote/command",
                    new JSONObject().put("action","voice_action").put("command",suggestion).put("confirmed",true),12000);
                message(reply.optString("message","已执行："+label));
            }catch(Exception error){message(error.getMessage());}
        });
    }

    private void showAnswer(JSONObject result){
        String suggestion=result.optString("suggestion");
        String transcript=result.optString("transcript");
        String answer=result.optString("reply");
        String label=suggestionLabel(suggestion);
        AlertDialog.Builder dialog=new AlertDialog.Builder(this);
        if(!label.isEmpty()){
            clearHeld();
            String detail="识别到："+transcript+(suggestion.equals("jump")?"\n请确认 Beni 四周和上方留有空地。":"");
            dialog.setTitle("确认"+label).setMessage(detail)
              .setNegativeButton("取消",null).setPositiveButton(label,(view,which)->{
                  if(!visible)return;
                  if(suggestion.equals("halt"))halt();
                  else runVoiceAction(suggestion,label);
              });
        }else dialog.setTitle("Beni 回答").setMessage(answer).setPositiveButton("关闭",null);
        dialog.show();
    }

    void cancelTalk(){voiceGeneration++;stopTalk();}
    void stopTalk(){talking=false;AudioRecord current=recorder;if(current!=null)try{current.stop();}catch(Exception ignored){} }
    boolean canTestKeys(){return !armed&&!requestingArm&&!talking&&lease.isEmpty();}
    boolean paired(){return !token.isEmpty();}
    JSONObject json(String path,JSONObject body,int timeout)throws Exception{
        return new JSONObject(new String(request(path,body==null?null:body.toString().getBytes("UTF-8"),"application/json",timeout),"UTF-8"));
    }
    HttpURLConnection open(String path,int timeout)throws Exception{
        return PinnedConnection.open(baseUrl+path,timeout,token);
    }
    private byte[] request(String path,byte[] body,String contentType,int timeout)throws Exception{
        HttpURLConnection connection=open(path,timeout);
        boolean completed=false;
        try{
            if(body!=null){connection.setRequestMethod("POST");connection.setDoOutput(true);connection.setFixedLengthStreamingMode(body.length);connection.setRequestProperty("Content-Type",contentType);try(OutputStream output=connection.getOutputStream()){output.write(body);}}
            int status=connection.getResponseCode();
            if(status==204){completed=true;return new byte[0];}
            InputStream input=status<400?connection.getInputStream():connection.getErrorStream();
            ByteArrayOutputStream output=new ByteArrayOutputStream();
            if(input!=null)try(InputStream stream=input){byte[] buffer=new byte[8192];int n;while((n=stream.read(buffer))!=-1){output.write(buffer,0,n);if(output.size()>1100000)throw new IOException("响应过大");}}
            completed=true;
            byte[] raw=output.toByteArray();
            if(status>=400){String error="家庭服务返回 "+status;try{error=new JSONObject(new String(raw,"UTF-8")).optString("error",error);}catch(Exception ignored){}throw new IOException(error);}
            return raw;
        }finally{if(!completed)connection.disconnect();}
    }
    @Override public void onBackPressed(){
        if(panel!=null&&!panel.page.equals("drive")){panel.show("drive");return;}
        super.onBackPressed();
    }
    void immersive(){getWindow().getDecorView().setSystemUiVisibility(View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY|View.SYSTEM_UI_FLAG_FULLSCREEN|View.SYSTEM_UI_FLAG_HIDE_NAVIGATION|View.SYSTEM_UI_FLAG_LAYOUT_STABLE|View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN|View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION);}
    void cancelPhysicalKeys(){voiceGeneration++;keyTrial.cancel();ui.removeCallbacks(voiceHold);physicalKeys.cancel();}
    @Override public void onWindowFocusChanged(boolean focus){
        super.onWindowFocusChanged(focus);
        if(focus)immersive();
        else{cancelPhysicalKeys();clearHeld();}
    }
    @Override protected void onResume(){super.onResume();visible=true;immersive();}
    @Override public boolean dispatchKeyEvent(KeyEvent event){
        int code=event.getKeyCode();
        if(!visible||code==KeyEvent.KEYCODE_BACK)return super.dispatchKeyEvent(event);
        int scan=event.getScanCode(), device=event.getDeviceId();
        if(!testingKeys){
            boolean camera=code==KeyEvent.KEYCODE_CAMERA;
            if(!camera&&code!=KeyEvent.KEYCODE_F1)return super.dispatchKeyEvent(event);
            if(event.getAction()==KeyEvent.ACTION_DOWN&&event.getRepeatCount()==0){
                if(physicalKeys.press(camera,device,event.getEventTime())&&!camera){
                    ui.postAtTime(voiceHold,event.getEventTime()+HardwareKeyTrial.LONG_MIN_MS);
                }
            }else if(event.getAction()==KeyEvent.ACTION_UP){
                if(physicalKeys.release(camera,device,event.getEventTime(),event.isCanceled())&&!camera){
                    ui.removeCallbacks(voiceHold);
                }
            }
            return true;
        }
        if(event.getAction()==KeyEvent.ACTION_DOWN&&event.getRepeatCount()==0){
            keyTrial.press(code,scan,device,event.getEventTime());
        }else if(event.getAction()==KeyEvent.ACTION_UP){
            String result=keyTrial.release(code,scan,device,event.getEventTime(),event.isCanceled());
            if(result!=null)panel.showKeyResult(result);
        }
        return true;
    }
    @Override protected void onPause(){visible=false;cancelPhysicalKeys();if(!testingKeys){release();stopTalk();}super.onPause();}
    @Override protected void onDestroy(){polls.shutdownNow();commands.shutdown();stopCommands.shutdown();super.onDestroy();}
}
