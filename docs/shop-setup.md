<div dir="rtl">

# تشغيل البرنامج على جهاز المحل

الكود بييجي من GitHub، والبيانات بتفضل على جهاز المحل بس في `C:\StoreData`.

## أول مرة

1. افتح PowerShell وسطّب البرامج المطلوبة، وبعدها اقفل الشباك وافتحه تاني:

```powershell
winget install Python.Python.3.13
winget install OpenJS.NodeJS.LTS
winget install Git.Git
```

2. نزّل البرنامج:

```powershell
git clone https://github.com/EngMohammedZewid/aal_zewid_store.git C:\ZewidStore
```

3. اقفل البرنامج على جهازك وانسخ `store.db` على فلاشة، وبعدها شغّل التثبيت (لو الفلاشة `E:`):

```powershell
powershell -ExecutionPolicy Bypass -File C:\ZewidStore\scripts\install-shop.ps1 -SourceDatabase E:\store.db -ExtraBackupDir E:\StoreBackups
```

هيظهر على سطح المكتب اختصارين: **Zewid Store** لفتح البرنامج، و**Update Zewid Store** للتحديث.

حسابات الدخول وكلمات السر بتتنقل مع `store.db`. من غير `-SourceDatabase` بيتعمل ملف بيانات فاضي ويطلب كلمتين سر جداد.

لو ملف بيانات المحل موجود، التثبيت مش هيستبدله حتى لو شغّلته تاني.

## التحديث

بعد قفل المحل افتح **Update Zewid Store**. بياخد نسخة احتياطية، ويقفل البرنامج، وينزّل التحديث، ويشغّله. لو أي خطوة فشلت بيرجّع النسخة القديمة لوحده.

ما تعدّلش ملفات البرنامج على جهاز المحل.

## النسخ الاحتياطي

- نسخة لكل يوم في `C:\StoreData\backups`، بتتحدث عند التشغيل وكل ساعة. بيتحفظ آخر 30 يوم.
- لو حددت `-ExtraBackupDir`، نفس النسخة بتتحط على الفلاشة كمان.
- من صفحة **الإعدادات** تقدر تشوف آخر نسخة وتعمل واحدة فوراً.

### استرجاع نسخة

1. اقفل البرنامج: أعد تشغيل الجهاز، وما تفتحش البرنامج.
2. في `C:\StoreData` غيّر اسم `store.db` إلى `store_old.db`، وامسح `store.db-wal` و`store.db-shm` لو موجودين.
3. انسخ ملف اليوم المطلوب من `backups` جوه `C:\StoreData` وسمّيه `store.db`.
4. افتح البرنامج من الاختصار.

</div>
