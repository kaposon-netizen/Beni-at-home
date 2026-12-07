package org.beni.home.remote;
import android.content.res.ColorStateList;
import android.graphics.Typeface;
import android.graphics.Bitmap;
import android.graphics.Canvas;
import android.graphics.Paint;
import android.graphics.drawable.GradientDrawable;
import android.graphics.drawable.RippleDrawable;
import android.graphics.drawable.StateListDrawable;
import android.text.TextUtils;
import android.util.TypedValue;
import android.view.*;
import android.widget.*;

import static org.beni.home.remote.LightPalette.*;

/** Sized for the actual 480×640, ~6 cm screen, independent of its reported 160 dpi. */
final class SmallScreenPanel {
    final MainActivity host;
    LinearLayout root;
    ThumbStick stick;
    volatile String page="drive";
    TextView empty, keyResult;
    private View previewReticle;
    private Button jump,huntButton,huntAccept;
    private ImageView huntImage;
    private TextView huntNote;
    private final Bitmap demoFrame=Bitmap.createBitmap(320,180,Bitmap.Config.ARGB_8888);
    private final Canvas demoCanvas=new Canvas(demoFrame);
    private final Paint demoPaint=new Paint(Paint.ANTI_ALIAS_FLAG);
    SmallScreenPanel(MainActivity host){
        this.host=host;
        host.status=label(host.getString(R.string.drive_offline),21);
        StateListDrawable statusSurfaces=new StateListDrawable();
        statusSurfaces.addState(new int[]{android.R.attr.state_selected},shape(GREEN_WASH,GREEN_LINE));
        statusSurfaces.addState(new int[0],shape(SURFACE,LINE));
        host.status.setBackground(statusSurfaces);
        host.status.setSingleLine(true);host.status.setEllipsize(TextUtils.TruncateAt.END);
        host.status.setPadding(px(10),0,px(10),0);host.hint=label("",22);host.hint.setSingleLine(true);host.hint.setEllipsize(TextUtils.TruncateAt.END);host.voiceHint=label("单向喊话，松开结束",24);
        host.image=new ImageView(host);host.image.setScaleType(ImageView.ScaleType.FIT_CENTER);
        host.arm=button(host.getString(R.string.drive_demo),v->host.toggleArm());host.arm.setTag("arm");
        buttonTone(host.arm,BRAND,BRAND,ON_BRAND);
        host.stand=button(host.getString(R.string.drive_stand),v->host.pose("stand"));host.stand.setTag("stand");
        host.fold=button(host.getString(R.string.drive_fold),v->host.pose("fold"));host.fold.setTag("fold");
        host.previewButton=button(host.getString(R.string.drive_preview),v->host.togglePreview());host.previewButton.setTag("preview");
        host.photoButton=button(host.getString(R.string.remote_photo),v->host.togglePhoto());host.photoButton.setTag("autophoto");
        host.talk=button("按住说话",null);host.talk.setTag("talk");host.talk.setTextSize(TypedValue.COMPLEX_UNIT_PX,px(38));
        host.talk.setOnTouchListener((v,event)->{
            if(event.getActionMasked()==MotionEvent.ACTION_DOWN){
                if(host.demo){host.talk.setText("离线演示中");return true;}
                host.startTalk();return true;
            }
            if(event.getActionMasked()==MotionEvent.ACTION_UP||event.getActionMasked()==MotionEvent.ACTION_CANCEL){
                if(event.getActionMasked()==MotionEvent.ACTION_CANCEL)host.cancelTalk();else host.stopTalk();host.talk.setText(host.talkButtonLabel());v.performClick();return true;}return true;
        });
        host.url=new EditText(host);host.url.setSingleLine(true);host.url.setText(host.baseUrl);font(host.url,24);host.url.setHint(host.getString(R.string.remote_address));
        host.code=new EditText(host);host.code.setSingleLine(true);host.code.setInputType(2);font(host.code,30);host.code.setHint(host.getString(R.string.remote_code));
        for(EditText field:new EditText[]{host.url,host.code}){
            field.setTextColor(TEXT);field.setHintTextColor(MUTED);
            field.setBackground(shape(PANEL,CONTROL_EDGE));
            field.setPadding(px(14),0,px(14),0);
        }
        show("drive");
    }
    int px(int size){return Math.round(size*host.getResources().getDisplayMetrics().widthPixels/480f);}
    private void font(TextView view,int size){view.setTextSize(TypedValue.COMPLEX_UNIT_PX,px(size));}
    private TextView label(String text,int size){TextView view=new TextView(host);view.setText(text);font(view,size);view.setTextColor(TEXT);view.setGravity(Gravity.CENTER_VERTICAL);return view;}
    private GradientDrawable shape(int fill,int border) {
        GradientDrawable drawable=new GradientDrawable();
        drawable.setColor(fill);
        drawable.setCornerRadius(px(16));
        drawable.setStroke(Math.max(1,px(2)),border);
        return drawable;
    }
    private void buttonTone(Button button,int fill,int border,int ink) {
        int[] disabled={-android.R.attr.state_enabled};
        StateListDrawable surfaces=new StateListDrawable();
        surfaces.addState(disabled,shape(SURFACE,LINE));
        GradientDrawable enabled=shape(fill,border);
        if(fill==BRAND||fill==RED_WASH)enabled.setCornerRadius(px(40));
        surfaces.addState(new int[0],enabled);
        button.setBackground(new RippleDrawable(ColorStateList.valueOf(0x22282828),surfaces,null));
        button.setTextColor(new ColorStateList(new int[][]{disabled,new int[0]},new int[]{DISABLED,ink}));
    }
    private Button button(String text,View.OnClickListener click) {
        Button button=new Button(host);
        button.setText(text);
        font(button,28);
        button.setTypeface(Typeface.create("sans-serif-medium",Typeface.NORMAL));
        button.setAllCaps(false);
        button.setMinHeight(0);
        button.setMinWidth(0);
        button.setPadding(px(4),0,px(4),0);
        buttonTone(button,PANEL,LINE,TEXT);
        button.setOnClickListener(click);
        return button;
    }
    private LinearLayout row(){LinearLayout row=new LinearLayout(host);row.setOrientation(0);return row;}
    private LinearLayout column(){LinearLayout column=new LinearLayout(host);column.setOrientation(1);return column;}
    private void detach(View view){if(view.getParent() instanceof ViewGroup)((ViewGroup)view.getParent()).removeView(view);}
    private void fixed(LinearLayout parent,View view,int width,int height){detach(view);parent.addView(view,new LinearLayout.LayoutParams(width<0?width:px(width),px(height)));}
    private void weighted(LinearLayout parent,View view,int height){detach(view);parent.addView(view,new LinearLayout.LayoutParams(0,px(height),1));}
    private void gap(LinearLayout parent,int size,boolean horizontal){View spacer=new View(host);parent.addView(spacer,new LinearLayout.LayoutParams(horizontal?px(size):1,horizontal?1:px(size)));}
    private void fullWeight(View view){detach(view);root.addView(view,new LinearLayout.LayoutParams(-1,0,1));}
    void show(String next){
        if(next.equals("keys")&&!host.canTestKeys()){host.message("请先结束遥控和喊话");return;}
        host.cancelPhysicalKeys();
        host.testingKeys=next.equals("keys");
        host.clearHeld();if(!next.equals("voice"))host.stopTalk();if(next.equals("settings"))host.release();page=next;
        root=column();root.setTag("page:"+next);root.setBackgroundColor(BACKGROUND);root.setPadding(px(12),px(8),px(12),px(8));host.setContentView(root);
        LinearLayout header=row();
        if(next.equals("drive")||next.equals("gimbal")){
            fixed(header,button(host.getString(R.string.drive_exit),v->host.finish()),80,80);gap(header,6,true);
            Button drive=button(host.getString(R.string.drive_drive),v->show("drive"));drive.setTag("tab-drive");weighted(header,drive,80);gap(header,6,true);
            Button gimbal=button(host.getString(R.string.drive_gimbal),v->show("gimbal"));gimbal.setTag("tab-gimbal");weighted(header,gimbal,80);gap(header,6,true);
            Button more=button(host.getString(R.string.drive_more),v->show("more"));more.setTag("more");fixed(header,more,80,80);
            Button selected=next.equals("drive")?drive:gimbal;buttonTone(selected,BRAND_WASH,BRAND_LINE,BRAND);
        }else{
            Button back=button(host.getString(R.string.remote_back),v->show("drive"));back.setTag("back");fixed(header,back,136,80);gap(header,12,true);
            String title=next.equals("hunt")?"本轮寻物":next.equals("keys")?host.getString(R.string.remote_keys):next.equals("voice")?"Beni 语音":next.equals("settings")?host.getString(R.string.remote_pairing):next.equals("video")?"镜头画面":host.getString(R.string.remote_title);
            weighted(header,label(title,28),80);
        }
        root.addView(header);gap(root,3,false);fixed(root,host.status,-1,32);gap(root,3,false);
        if(page.equals("drive")||page.equals("gimbal")){
            huntButton=button(host.getString(R.string.drive_hunt),v->show("hunt"));fixed(root,huntButton,-1,58);
            huntButton.setVisibility(!host.demo&&host.hunt!=null?View.VISIBLE:View.GONE);
        }
        if(next.equals("drive")||next.equals("gimbal")){
            fullWeight(preview());gap(root,8,false);
            LinearLayout controls=row();
            final boolean camera=next.equals("gimbal");
            stick=new ThumbStick(host,new ThumbStick.Listener(){
                public boolean allowed(){return host.demo?host.demoPreview:host.canDrive();}
                public void unavailable(){host.message("先开启画面并启用遥控；也可选「离线试用」");}
                public void changed(float vertical,float horizontal){host.updateStick(camera,vertical,horizontal);}
            });
            if(camera){
                stick.setTag("gimbal-stick");
                stick.setContentDescription(host.getString(R.string.drive_camera_stick));
            }
            weighted(controls,stick,256);
            gap(controls,12,true);
            LinearLayout poses=column(), movement=row();
            fixed(poses,host.arm,-1,80);gap(poses,8,false);
            weighted(movement,host.stand,80);gap(movement,6,true);weighted(movement,host.fold,80);
            poses.addView(movement);gap(poses,8,false);
            jump=button(host.getString(R.string.drive_jump),v->host.confirmJump());jump.setTag("jump");
            fixed(poses,jump,-1,80);fixed(controls,poses,176,256);root.addView(controls);
        }else if(next.equals("hunt")){
            huntNote=label("",22);root.addView(huntNote);
            huntImage=new ImageView(host);huntImage.setScaleType(ImageView.ScaleType.FIT_CENTER);
            fullWeight(huntImage);
            huntAccept=button("带我去看看",v->host.acceptHunt());fixed(root,huntAccept,-1,80);
        }else if(next.equals("more")){
            LinearLayout menu=column();
            Button voice=button(host.getString(R.string.remote_voice),v->show("voice"));voice.setTag("menu-voice");
            Button settings=button(host.getString(R.string.remote_pairing),v->show("settings"));settings.setTag("menu-settings");
            Button trial=button(host.demo?host.getString(R.string.drive_exit_demo):host.getString(R.string.remote_trial),v->{host.demo=!host.demo;host.demoPreview=true;host.release();show("drive");host.message(host.demo?"离线演示，不发送指令":"已退出离线演示");});trial.setTag("menu-demo");
            LinearLayout first=row();weighted(first,voice,88);gap(first,12,true);weighted(first,host.previewButton,88);menu.addView(first);gap(menu,12,false);
            LinearLayout second=row();weighted(second,settings,88);gap(second,12,true);weighted(second,trial,88);menu.addView(second);
            gap(menu,12,false);
            LinearLayout third=row();weighted(third,host.photoButton,88);gap(third,12,true);
            weighted(third,button(host.getString(R.string.remote_keys),v->show("keys")),88);menu.addView(third);gap(menu,12,false);
            fullWeight(menu);
        }else if(next.equals("keys")){
            LinearLayout trial=column();
            LinearLayout choices=row();
            weighted(choices,button("试拍照键",v->selectKey(true)),96);gap(choices,12,true);
            weighted(choices,button("试语音键",v->selectKey(false)),96);
            trial.addView(choices);
            gap(trial,12,false);keyResult=label("",26);fixed(trial,keyResult,-1,140);fullWeight(trial);
            selectKey(true);
        }else if(next.equals("voice")){
            LinearLayout content=column();gap(content,8,false);
            LinearLayout modes=row();
            weighted(modes,button("单向喊话",v->selectVoice(false)),80);gap(modes,8,true);
            weighted(modes,button("语音问答",v->selectVoice(true)),80);
            content.addView(modes);gap(content,6,false);fixed(content,host.voiceHint,-1,52);
            fixed(content,host.hint,-1,36);
            fixed(content,host.talk,-1,164);fullWeight(content);refreshVoiceMode();
        }else if(next.equals("settings")){
            ScrollView scroll=new ScrollView(host);LinearLayout form=column();scroll.addView(form);fixed(form,label(host.getString(R.string.remote_server),24),-1,48);fixed(form,host.url,-1,88);gap(form,12,false);fixed(form,host.code,-1,88);gap(form,12,false);
            Button pair=button(host.getString(R.string.remote_submit),v->host.pair());pair.setTag("pair");fixed(form,pair,-1,88);fixed(form,label(host.getString(R.string.remote_note),22),-1,64);fullWeight(scroll);
        }else fullWeight(preview());
        gap(root,8,false);
        Button halt=button(host.testingKeys?host.getString(R.string.drive_cancel_trial):host.getString(R.string.drive_pause),v->{host.clearHeld();if(host.testingKeys){host.keyTrial.cancel();showKeyResult("已取消本次按键试用");return;}if(host.demo){host.message("离线暂停：摇杆已归零");return;}host.halt();});halt.setTag("halt");buttonTone(halt,RED_WASH,RED_LINE,RED);font(halt,32);fixed(root,halt,-1,88);
        refresh();host.immersive();
    }
    private void selectVoice(boolean question){
        host.cancelTalk();host.questionMode=question;refreshVoiceMode();
    }
    private void refreshVoiceMode(){
        host.talk.setText(host.talkButtonLabel());
        host.voiceHint.setText(host.questionMode?"本机识别，动作需确认":"单向喊话，松开结束");
    }
    private void selectKey(boolean camera){
        host.keyTrial.select(camera);
        showKeyResult(camera?"请短按实体拍照键":"请长按实体语音键，再松开");
    }
    void showKeyResult(String result){keyResult.setText(result);}
    void showDemoFrame(float x,float y,float heading,boolean moving){
        demoCanvas.drawColor(SURFACE);
        float center=160-x*64-heading*44;
        demoPaint.setColor(CONTROL_EDGE);
        float horizon=82+y*34;
        for(int i=0;i<4;i++)demoCanvas.drawLine(0,horizon+i*i*8,320,horizon+i*i*8,demoPaint);
        for(int i=-3;i<=3;i++)demoCanvas.drawLine(center,horizon,center+i*100,180,demoPaint);
        demoPaint.setColor(BRAND);demoCanvas.drawRoundRect(center-21,horizon-30,center+21,horizon+4,6,6,demoPaint);
        demoPaint.setColor(TEXT);demoPaint.setTextSize(17);
        demoCanvas.drawText(moving?"模拟画面 · 正在移动":"模拟画面 · 已停止",12,161,demoPaint);
        host.image.setImageBitmap(demoFrame);host.image.invalidate();
    }
    boolean displaysPreview(){
        return page.equals("drive") || page.equals("gimbal") || page.equals("video");
    }
    private FrameLayout preview(){
        FrameLayout frame=new FrameLayout(host);
        frame.setBackground(shape(SURFACE,LINE));
        frame.setClipToOutline(true);
        detach(host.image);frame.addView(host.image,new FrameLayout.LayoutParams(-1,-1));
        previewReticle=new View(host) {
            private final Paint ink=new Paint(Paint.ANTI_ALIAS_FLAG);

            @Override protected void onDraw(Canvas canvas) {
                if (((View)getParent()).getHeight()<px(110)) return;
                float cx=getWidth()/2f, cy=getHeight()/2f;
                ink.setColor(CONTROL_EDGE);
                ink.setStyle(Paint.Style.STROKE);
                ink.setStrokeWidth(Math.max(1,px(2)));
                canvas.drawCircle(cx,cy,px(13),ink);
                canvas.drawLine(cx-px(25),cy,cx-px(9),cy,ink);
                canvas.drawLine(cx+px(9),cy,cx+px(25),cy,ink);
                canvas.drawLine(cx,cy-px(25),cx,cy-px(9),ink);
                canvas.drawLine(cx,cy+px(9),cx,cy+px(25),ink);
            }
        };
        FrameLayout.LayoutParams reticle=new FrameLayout.LayoutParams(px(56),px(56),Gravity.CENTER);
        reticle.bottomMargin=px(30);
        frame.addView(previewReticle,reticle);
        empty=label(host.getString(R.string.drive_wait),26);empty.setTextColor(MUTED);empty.setGravity(Gravity.CENTER);
        frame.addView(empty,new FrameLayout.LayoutParams(-1,px(56),Gravity.BOTTOM));
        detach(host.previewButton);
        FrameLayout.LayoutParams toggle=new FrameLayout.LayoutParams(px(146),px(80),Gravity.TOP|Gravity.END);
        toggle.setMargins(0,px(5),px(5),0);
        frame.addView(host.previewButton,toggle);
        frame.setOnClickListener(v->{if(!page.equals("video"))show("video");});
        return frame;
    }
    void refresh(){
        org.json.JSONObject task=host.demo?null:host.hunt;
        if(huntButton!=null)huntButton.setVisibility(task!=null?View.VISIBLE:View.GONE);
        if(page.equals("hunt")&&huntAccept!=null){
            huntNote.setText(task==null?"当前没有共享的寻物任务":task.optString("message"));
            huntImage.setImageBitmap(task==null?null:host.huntPhoto());
            huntAccept.setVisibility(task!=null&&!task.isNull("offer")?View.VISIBLE:View.GONE);
        }
        String connection=host.connected ? (host.armed?host.getString(R.string.drive_armed):host.getString(R.string.drive_connected)) :
                host.serverReachable ? host.getString(R.string.drive_mac_online) :
                host.paired() ? host.getString(R.string.drive_offline) : host.getString(R.string.drive_unpaired);
        String transientHint=host.activeHint();
        String baseStatus=host.testingKeys?host.getString(R.string.drive_key_trial):host.demo?host.getString(R.string.drive_demo_active):connection;
        host.status.setText(transientHint.isEmpty()?baseStatus:transientHint);
        boolean online=host.serverReachable&&!host.demo&&!host.testingKeys;
        host.status.setSelected(online);
        host.status.setTextColor(!transientHint.isEmpty()?TEXT:(online?GREEN:MUTED));
        host.arm.setText(host.demo?host.getString(R.string.drive_exit_demo):!host.connected?host.getString(R.string.drive_demo):host.armed?host.getString(R.string.drive_disarm):host.getString(R.string.drive_arm));host.arm.setEnabled(!host.requestingArm&&!host.haltPending);
        host.previewButton.setText(host.demo?(host.demoPreview?host.getString(R.string.drive_drop):host.getString(R.string.drive_restore)):host.preview?host.getString(R.string.drive_close):host.getString(R.string.drive_preview));host.previewButton.setEnabled(host.connected||host.demo);
        host.photoButton.setText(host.photoPending?"正在切换…":(host.demo?host.demoPhotoActive:host.photoActive)?"结束拍摄":host.getString(R.string.remote_photo));
        host.photoButton.setEnabled(!host.photoPending&&(host.demo||host.connected));
        host.stand.setEnabled(host.armed||host.demo);host.fold.setEnabled(host.armed||host.demo);host.talk.setEnabled(host.connected||host.demo);
        if(empty!=null) {
            boolean showPlaceholder=!(host.demo?host.demoPreview:host.preview&&host.frameAvailable);
            empty.setVisibility(showPlaceholder?View.VISIBLE:View.GONE);
            previewReticle.setVisibility(showPlaceholder?View.VISIBLE:View.GONE);
        }
        if(empty!=null)empty.setText(host.demo?host.getString(R.string.drive_demo_stopped):host.preview?host.getString(R.string.drive_wait_frame):host.connected?host.getString(R.string.drive_preview_off):host.getString(R.string.drive_waiting));
        if(host.demo?!host.demoPreview:!host.preview)host.image.setImageDrawable(null);
        if(stick!=null)stick.invalidate();
        if(jump!=null)jump.setEnabled(host.demo||host.canDrive());
    }
}
