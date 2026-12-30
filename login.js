// Giriş sayfası. <head> içinde beklemeden yüklenir: tema, sayfa çizilmeden uygulanır.
try{if(localStorage.getItem("hesap.theme")==="dark")document.documentElement.setAttribute("data-theme","dark")}catch(e){}

document.addEventListener('DOMContentLoaded',()=>{
  const $=id=>document.getElementById(id);
  const form=$('auth-form'), message=$('auth-message'), username=$('username'), password=$('password'), repeat=$('password-repeat'), recoveryCode=$('recovery-code'), inviteCode=$('invite-code'), submit=$('auth-submit'), codeValue=$('code-value');
  const modes={
    login:{title:'Hesabınıza giriş yapın',subtitle:'Gelir ve giderlerinizi yönetmek için oturum açın.',submit:'Giriş yap',url:'/api/auth/login',password:'Şifre',copy:'Hesabınız yok mu?',link:'Hesap oluştur',other:'register'},
    register:{title:'Yeni hesap oluştur',subtitle:'Yeni hesabınız için bir kullanıcı adı ve şifre belirleyin.',submit:'Hesap oluştur',url:'/api/auth/register',password:'Şifre',copy:'Zaten hesabınız var mı?',link:'Giriş yap',other:'login',done:'Hesabınız oluşturuldu.'},
    recover:{title:'Şifrenizi yenileyin',subtitle:'Kurtarma kodunuzla yeni bir şifre belirleyin.',submit:'Şifreyi yenile',url:'/api/auth/recover',password:'Yeni şifre',copy:'Şifrenizi hatırladınız mı?',link:'Giriş yap',other:'login',done:'Şifreniz yenilendi. Kullandığınız kod artık geçersiz; yeni kodunuzu saklayın.'},
  };
  let mode='login';

  function setMode(next){
    const text=modes[next], recovering=next==='recover';
    if(recovering||mode==='recover')for(const input of [password,repeat,recoveryCode])input.value='';
    mode=next;
    $('auth-title').textContent=text.title;$('auth-subtitle').textContent=text.subtitle;submit.textContent=text.submit;$('password-label').textContent=text.password;
    $('switch-copy').textContent=text.copy;$('switch-mode').textContent=text.link;$('forgot-line').hidden=next!=='login';
    password.autocomplete=next==='login'?'current-password':'new-password';password.minLength=next==='login'?4:8;$('password-hint').hidden=next==='login';
    // Gizli alanlar devre dışı kalır; yoksa tarayıcı boş zorunlu alan yüzünden formu göndermez.
    $('recovery-field').hidden=$('repeat-field').hidden=recoveryCode.disabled=repeat.disabled=!recovering;
    $('invite-field').hidden=inviteCode.disabled=next!=='register';
    message.textContent='';
  }
  $('switch-mode').addEventListener('click',()=>setMode(modes[mode].other));
  $('forgot-button').addEventListener('click',()=>{setMode('recover');(username.value?recoveryCode:username).focus();});

  document.querySelectorAll('.password-toggle').forEach(toggle=>toggle.addEventListener('click',()=>{
    const input=toggle.previousElementSibling, show=input.type==='password';
    input.type=show?'text':'password';toggle.textContent=show?'Gizle':'Göster';toggle.setAttribute('aria-label',`${toggle.dataset.field} ${show?'gizle':'göster'}`);
  }));

  // Kurtarma kodu yalnızca bu ekranda durur; "Kodu sakladım" onayı verilmeden uygulamaya geçilmez.
  const warnBeforeLeaving=event=>{event.preventDefault();event.returnValue='';};
  function showCode(code,done){
    form.reset();$('auth-entry').hidden=true;$('code-panel').hidden=false;
    $('auth-title').textContent='Kurtarma kodunuzu saklayın';$('auth-subtitle').textContent=done;
    codeValue.value=code;window.addEventListener('beforeunload',warnBeforeLeaving);codeValue.focus();codeValue.select();
  }
  $('code-copy').addEventListener('click',async()=>{
    try{await navigator.clipboard.writeText(codeValue.value);$('code-status').textContent='Kod kopyalandı.';}
    catch(error){$('code-status').textContent='Kod kopyalanamadı. Seçili kodu elle kopyalayın veya bir yere yazın.';codeValue.focus();codeValue.select();}
  });
  $('code-saved').addEventListener('change',event=>{$('code-continue').disabled=!event.target.checked;});
  $('code-continue').addEventListener('click',()=>{codeValue.value='';window.removeEventListener('beforeunload',warnBeforeLeaving);location.replace('/#dashboard');});

  function showError(text,field){message.textContent=text;field?.focus();}
  form.addEventListener('submit',async event=>{
    event.preventDefault();if(submit.disabled)return;
    const sent=mode, body={username:username.value};message.textContent='';
    if(sent==='recover'){
      if(recoveryCode.value.replace(/[\s-]/g,'').length!==16){showError('Kurtarma kodu 16 harf ve rakamdan oluşur.',recoveryCode);return;}
      if(password.value!==repeat.value){showError('Yeni şifreler eşleşmiyor.',repeat);return;}
      body.recovery_code=recoveryCode.value;body.new_password=password.value;
    }else body.password=password.value;
    if(sent==='register'&&inviteCode.value.trim())body.invite_code=inviteCode.value;
    submit.disabled=$('switch-mode').disabled=$('forgot-button').disabled=true;
    try{
      const response=await fetch(modes[sent].url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}).catch(()=>{throw new Error('Sunucuya ulaşılamadı.');});
      const data=await response.json().catch(()=>({}));
      if(!response.ok)throw Object.assign(new Error(data.error||'İşlem tamamlanamadı.'),{status:response.status});
      if(data.recovery_code)showCode(data.recovery_code,modes[sent].done);else location.replace('/#dashboard');
    }catch(error){
      submit.disabled=$('switch-mode').disabled=$('forgot-button').disabled=false;
      showError(error.message,/^Davet/.test(error.message)?inviteCode:sent!=='recover'?null:error.status===403?recoveryCode:error.status===400?password:submit);
    }
  });
});
